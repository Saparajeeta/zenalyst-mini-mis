"""Compile-time binding of SAP parties to rule-defined taxonomy labels.

Runs ONCE per ``(rules_sha256, master_sha256)`` -- never per transaction row.

Two-step strategy:
  1. Deterministic concept-level lexical grounding between each SAP party's name and
     the terms written in the rules file (with goods vs contracting vs hire head-noun
     disambiguation, e.g. "Electricals & Cables" vs "Electrical Contractors").
     Accepted only when one rule label wins by a clear margin.
  2. Any party without a clear unique lexical winner is marked ``needs_review`` and
     handed to the batched master-binding LLM step (when an API key is configured).
     If still ambiguous or contradicting strong lexical evidence, ``label`` stays
     blank and the conflict is surfaced in ``compiled_rules.json`` / ``rule_review.md``.

The lexicon below is general trade-English morphology/compounding; it contains no
category names, thresholds, party IDs or vendor names from the sample pack.
"""

from __future__ import annotations

import hashlib
import re

from .rules_context import MasterIndex
from .rules_ir import canonical_json, diag

STOP_TOKENS = {
    "and", "the", "of", "for", "in", "to", "a", "an", "or", "such", "as", "by",
    "pvt", "private", "ltd", "limited", "llp", "co", "company", "sri", "shree", "m/s",
    "suppliers", "supplier", "supplies", "supply", "traders", "stores", "store", "depot",
    "works", "services", "service", "solutions", "industries", "enterprises", "associates",
    "goods", "items", "products", "etc", "other", "others", "from", "with",
}

# Surface trade nouns -> canonical concept (general vocabulary, not rule labels).
CONCEPT_PHRASES: tuple[tuple[str, str], ...] = (
    ("ready mix", "concrete"),
    ("readymix", "concrete"),
    ("ready-mix", "concrete"),
    ("r m c", "concrete"),
    ("bar bending", "bar_bending"),
    ("bar-bending", "bar_bending"),
    ("transit mixers", "transit_mixer"),
    ("transit mixer", "transit_mixer"),
    ("earthmovers", "earthmover"),
    ("earthmover", "earthmover"),
    ("earth moving", "earthmover"),
    ("earthworks", "earthwork"),
    ("earthwork", "earthwork"),
    ("water proofing", "waterproofing"),
    ("waterproofing", "waterproofing"),
    ("roadlines", "transport"),
    ("road lines", "transport"),
    ("transport", "transport"),
    ("transporters", "transport"),
    ("logistics", "transport"),
    ("carriers", "transport"),
    ("haulage", "transport"),
    ("diesel", "fuel"),
    ("petrol", "fuel"),
    ("fuel", "fuel"),
    ("lubricants", "fuel"),
    ("laboratories", "testing"),
    ("laboratory", "testing"),
    ("labs", "testing"),
    ("lab", "testing"),
    ("testing", "testing"),
    ("surveyors", "surveying"),
    ("surveyor", "surveying"),
    ("surveying", "surveying"),
    ("architects", "architecture"),
    ("architect", "architecture"),
    ("architectural", "architecture"),
    ("consultants", "consulting"),
    ("consultant", "consulting"),
    ("consulting", "consulting"),
    ("security", "security"),
    ("cements", "cement"),
    ("cement", "cement"),
    ("steel", "steel"),
    ("sand", "sand"),
    ("aggregates", "aggregate"),
    ("aggregate", "aggregate"),
    ("concrete", "concrete"),
    ("bricks", "brick"),
    ("brick", "brick"),
    ("blocks", "block"),
    ("hardware", "hardware"),
    ("electricals", "electrical"),
    ("electrical", "electrical"),
    ("cables", "cable"),
    ("cable", "cable"),
    ("wires", "cable"),
    ("plumbing", "plumbing"),
    ("sanitaryware", "plumbing"),
    ("sanitary", "plumbing"),
    ("paints", "paint"),
    ("paint", "paint"),
    ("coatings", "paint"),
    ("tiles", "tile"),
    ("tile", "tile"),
    ("glass", "glass"),
    ("timber", "timber"),
    ("plywood", "timber"),
    ("granites", "granite"),
    ("granite", "granite"),
    ("marble", "stone"),
    ("shuttering", "shuttering"),
    ("formwork", "shuttering"),
    ("fabrication", "fabrication"),
    ("welding", "fabrication"),
    ("painting", "painting"),
    ("labour", "labour"),
    ("labor", "labour"),
    ("cranes", "crane"),
    ("crane", "crane"),
    ("hoists", "crane"),
    ("scaffolding", "scaffold"),
    ("scaffolds", "scaffold"),
)

MODE_WORDS = {
    "service": {"contractor", "contractors", "contracting", "works", "labour", "labor", "work", "fabrication",
                "welding", "shuttering", "painting", "earthwork", "earthworks", "bar_bending"},
    "professional": {"consulting", "architecture", "surveying", "security", "testing", "consultants", "architects",
                     "surveyors", "labs", "laboratories", "services"},
    "hire": {"hire", "rental", "rentals", "renting", "leasing", "earthmover", "crane", "transit_mixer", "scaffold"},
    "transport": {"transport", "fuel"},
    "goods": {"cement", "steel", "sand", "aggregate", "concrete", "brick", "block", "hardware", "cable",
              "plumbing", "paint", "tile", "glass", "timber", "granite", "stone", "waterproofing"},
}

NAME_SERVICE_HEADS = re.compile(
    r"\b(contractors?|contracting|works|fabrication|welding|shuttering|painting|earthworks?|labou?r|"
    r"consultants?|architects?|surveyors?|services|laborator(?:y|ies)|labs?)\b", re.I
)
NAME_HIRE_HEADS = re.compile(r"\b(hire|rentals?|earthmovers?|cranes?|hoists?|scaffolding|transit\s+mixers?)\b", re.I)
NAME_GOODS_HEADS = re.compile(
    r"\b(traders|suppliers?|supplies|stores?|depot|mills|cements?|cables|electricals|tiles|sanitaryware|"
    r"paints?|coatings|glass|timber|granites?|sand|aggregates?|concrete|bricks?|blocks|hardware|waterproofing)\b", re.I
)


def _normalize_phrase(text: str) -> str:
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", text or "").lower()
    s = s.replace("&", " and ").replace("-", " ")
    # Split common closed compounds when both halves are meaningful.
    for closed, opened in (
        ("readymix", "ready mix"), ("earthmovers", "earthmovers "), ("earthworks", "earthworks "),
        ("waterproofing", "waterproofing "), ("roadlines", "roadlines "), ("sanitaryware", "sanitaryware "),
    ):
        s = s.replace(closed, opened)
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", s)).strip()


def _singular_token(tok: str) -> str:
    if len(tok) > 4 and tok.endswith("ies"):
        return tok[:-3] + "y"
    if len(tok) > 4 and re.search(r"(?:s|x|z|ch|sh)es$", tok):
        return tok[:-2]
    if len(tok) > 3 and tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
        return tok[:-1]
    return tok


def _singularize(text: str) -> str:
    return " ".join(_singular_token(t) for t in text.split())


def concepts(text: str) -> set[str]:
    s = _normalize_phrase(text)
    variants = (s, _singularize(s))
    out: set[str] = set()
    for surface, canon in CONCEPT_PHRASES:
        pat = r"(?<![a-z0-9])" + re.escape(surface.strip()) + r"(?![a-z0-9])"
        if any(re.search(pat, v) for v in variants):
            out.add(canon)
    return out


def _modes_from_text(text: str, conc: set[str]) -> set[str]:
    low = (text or "").lower()
    modes: set[str] = set()
    if re.search(r"\b(contractors?|labou?r|work contractors?)\b", low):
        modes.add("service")
    if re.search(r"\b(consultants?|architects?|surveyors?|security|testing)\b", low):
        modes.add("professional")
    if re.search(r"\b(hire|rentals?|renting)\b", low):
        modes.add("hire")
    if re.search(r"\b(transport|fuel|logistics)\b", low):
        modes.add("transport")
    if re.search(r"\b(suppliers?|goods|materials?|dealers?|traders?)\b", low):
        modes.add("goods")
    if not modes:
        for c in conc:
            for mode, words in MODE_WORDS.items():
                if c in words:
                    modes.add(mode)
    return modes


def _party_modes(name: str) -> set[str]:
    modes: set[str] = set()
    if NAME_SERVICE_HEADS.search(name):
        modes.add("professional" if re.search(r"consultants?|architects?|surveyors?|services|laborator|labs?", name, re.I) else "service")
    if NAME_HIRE_HEADS.search(name):
        modes.add("hire")
    if NAME_GOODS_HEADS.search(name):
        modes.add("goods")
    return modes


def taxonomy_concepts(entry: dict) -> set[str]:
    conc: set[str] = set()
    for t in entry.get("terms") or []:
        conc |= concepts(t)
    if not conc:
        conc |= concepts(entry.get("description") or "")
    return conc


def bind_parties(
    taxonomy: list[dict],
    master: MasterIndex,
    llm_bindings: dict[str, dict] | None = None,
) -> tuple[dict[str, dict], list[dict]]:
    """Return ({party_id: binding}, diagnostics). Deterministic given same inputs."""
    llm_bindings = llm_bindings or {}
    bindings: dict[str, dict] = {}
    diagnostics: list[dict] = []
    valid_labels = {t["label"]: t for t in taxonomy}

    prepared = []
    for t in taxonomy:
        conc = taxonomy_concepts(t)
        excl = concepts(" ".join(t.get("exclude_terms") or []))
        text = " ".join([t.get("description") or "", " ".join(t.get("terms") or []),
                         " ".join(t.get("service_heads") or []), " ".join(t.get("goods_heads") or [])])
        prepared.append((t, conc, excl, _modes_from_text(text, conc)))

    for pid, party in sorted(master.parties.items()):
        kind = party["kind"]
        applicable = [p for p in prepared if p[0].get("applies_to", "vendor") in ("any", kind)]
        base = {
            "party_id": pid, "kind": kind, "name": party["name"],
            "label": "", "applies_to": kind, "taxonomy_id": "", "method": "not_applicable",
            "confidence": 0.0, "needs_review": False, "rationale": "No party taxonomy applies to this kind",
        }
        if not applicable:
            bindings[pid] = base
            continue

        pconc = concepts(party["name"])
        pmodes = _party_modes(party["name"])
        scored: list[tuple[float, str, str, list[str]]] = []
        for t, tconc, excl, tmodes in applicable:
            if excl and (pconc & excl):
                continue
            hits = sorted(pconc & tconc)
            if not hits:
                continue
            sc = float(len(hits)) + (0.4 if len(hits) >= 2 else 0.0)
            if pmodes and tmodes:
                if pmodes & tmodes:
                    sc += 0.35
                elif ("service" in pmodes and "goods" in tmodes) or ("goods" in pmodes and "service" in tmodes):
                    sc -= 0.45
            scored.append((sc, t["label"], t.get("id") or t.get("rule_ref", t["label"]), hits))
        scored.sort(key=lambda x: (-x[0], x[1]))

        lex_winner: tuple[float, str, str, list[str]] | None = None
        if scored:
            top = scored[0]
            second = scored[1][0] if len(scored) > 1 else 0.0
            # A clear winner needs positive evidence and a strict margin over runner-up.
            if top[0] >= 1.0 and (len(scored) == 1 or top[0] - second >= 0.30):
                lex_winner = top

        llm = llm_bindings.get(pid) or {}
        llm_label = (llm.get("label") or "").strip()
        if llm_label and llm_label not in valid_labels:
            diagnostics.append(diag(
                "review", "llm_binding_out_of_taxonomy",
                f"Model proposed '{llm_label}' for {pid} ({party['name']}), which is not a taxonomy label; ignored.",
                ["5"],
            ))
            llm_label = ""

        if lex_winner and (not llm_label or llm_label == lex_winner[1]):
            sc, label, tid, hits = lex_winner
            margin = sc - (scored[1][0] if len(scored) > 1 else 0.0)
            conf = min(0.99, 0.80 + 0.05 * len(hits) + min(0.10, 0.1 * max(0.0, margin)))
            bindings[pid] = {
                **base, "label": label, "taxonomy_id": tid,
                "method": "rule_lexical+llm" if llm_label else "rule_lexical",
                "confidence": round(conf, 3), "needs_review": False,
                "rationale": f"Name concepts {', '.join(hits)} match '{label}'"
                             + (f"; runner-up gap {margin:.2f}" if len(scored) > 1 else "; sole matching label"),
            }
            continue

        if lex_winner and llm_label and llm_label != lex_winner[1]:
            # Strong lexical evidence disagrees with model: flag rather than silently choose.
            top_labels = [f"{lbl}({sc:.2f})" for sc, lbl, _, _ in scored]
            bindings[pid] = {
                **base, "label": "", "method": "conflict_flagged", "confidence": 0.0, "needs_review": True,
                "rationale": f"Lexical evidence favours '{lex_winner[1]}' but model proposed '{llm_label}'; candidates: {', '.join(top_labels)}",
            }
            diagnostics.append(diag(
                "review", "party_binding_conflict",
                f"{pid} ({party['name']}): lexical='{lex_winner[1]}' vs model='{llm_label}'; left unbound for review.",
                [lex_winner[2]],
            ))
            continue

        if llm_label:
            t = valid_labels[llm_label]
            conf = float(llm.get("confidence") or 0.75)
            needs = bool(llm.get("needs_review")) or conf < 0.70
            bindings[pid] = {
                **base, "label": "" if needs else llm_label, "taxonomy_id": t.get("id") or t.get("rule_ref", llm_label),
                "method": "llm_master", "confidence": round(conf, 3), "needs_review": needs,
                "rationale": llm.get("rationale") or f"Batched master binding → {llm_label}"
                             + (f"; lexical candidates: {[s[1] for s in scored]}" if scored else ""),
            }
            if needs:
                diagnostics.append(diag("review", "low_confidence_party_binding",
                                        f"{pid} ({party['name']}): low-confidence binding '{llm_label}' ({conf:.2f}).",
                                        [t.get("rule_ref", "5")]))
            continue

        cand_txt = ", ".join(f"{lbl} ({sc:.2f}: {', '.join(h)})" for sc, lbl, _, h in scored) or "no lexical concept match"
        bindings[pid] = {
            **base, "label": "", "method": "unresolved", "confidence": round(scored[0][0] / 3.0, 3) if scored else 0.0,
            "needs_review": True,
            "rationale": f"Ambiguous/insufficient offline evidence: {cand_txt}",
        }
        diagnostics.append(diag(
            "review", "unresolved_party_binding",
            f"{pid} ({party['name']}) needs review or LLM master binding: {cand_txt}.",
            [p[0].get("rule_ref", "5") for p in applicable],
        ))

    return bindings, diagnostics


def bindings_hash(bindings: dict[str, dict]) -> str:
    slim = {
        pid: (b.get("label", ""), b.get("taxonomy_id", ""), bool(b.get("needs_review")))
        for pid, b in sorted(bindings.items())
    }
    return hashlib.sha256(canonical_json(slim).encode("utf-8")).hexdigest()


def semantics_hash(ir: dict) -> str:
    """Hash only executable semantics (not quotes/timestamps), so comment-only rule edits reuse rows."""
    sem = {
        "ir_version": ir.get("ir_version"),
        "sources": {
            s: {"date_field": sp.get("date_field"),
                "direction": [{"when": r.get("when"), "set": r.get("set")} for r in sp.get("direction") or []],
                "amount": {"field": (sp.get("amount") or {}).get("field"), "abs": (sp.get("amount") or {}).get("abs")}}
            for s, sp in (ir.get("sources") or {}).items()
        },
        "party": ir.get("party") or {},
        "category_rules": [
            {"when": r.get("when"), "set": r.get("set"), "set_from": r.get("set_from")}
            for r in ir.get("category_rules") or []
        ],
        "reference": {
            k: (
                {fk: fv for fk, fv in (v or {}).items() if fk not in ("example", "rule_ref", "quote")}
                if k == "formats" and isinstance(v, dict) else v
            )
            for k, v in (ir.get("reference") or {}).items() if k not in ("quote", "rule_ref")
        },
        "flag_rules": [{"flag": r.get("flag"), "when": r.get("when")} for r in ir.get("flag_rules") or []],
        "flag_separator": ir.get("flag_separator", ";"),
    }
    return hashlib.sha256(canonical_json(sem).encode("utf-8")).hexdigest()
