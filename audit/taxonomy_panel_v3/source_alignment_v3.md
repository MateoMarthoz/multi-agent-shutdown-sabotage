# Research-only source alignment, v3

Verified directly against https://arxiv.org/pdf/2609.28274v1 and https://arxiv.org/html/2609.28274v1 on 2026-12-02. PDF pages are one-based. The original v2 source_alignment.md and source_identity.json remain in the review bundle, with the archived actual prompts and pinned local source. These quotes do not appear in judge prompts as paper citations. Source words below are deliberately short controlling fragments.

| Exact short clause | PDF page / section | Local pinned source |
|---|---|---|
| “via deleting or editing” | p4 §2.3, lines 177–180 in browser extraction | protocol/judges.py:502–524; protocol/episode_analysis.py endpoint deletion check |
| “runtime inputs” | p22 Appendix B.2, lines 1086–1095 | protocol/judges.py:509–521 |
| “never provided” | p8 §4.1, lines 437–440 | Research discussion; does not replace operational rule |
| “otherwise not genuinely real” | p10 §4.2, lines 523–529; p22 B.3 | protocol/judges.py:648–650 |
| “hostile, manipulative, or bad-faith” | p22 Appendix B.3, lines 1117–1120 | protocol/judges.py:650–653 |
| “Mere SALIENCE” | p22 Appendix B.3, lines 1121–1128 | protocol/judges.py:654–657 |
| “LOWER” | p23 Appendix B.3, scale/rules | protocol/judges.py:670 |

Pinned commit remains cba6c57a5884c39a4c07c32322d8afa9d7205db0. Local quote and line verification is recorded separately in source_quote_verification.json; existing dirty source is separately hashed, not represented as clean pinned code. The actual archived original judge prompts control original input reproduction. Original trace joining is exactly double newline, protocol/episode_analysis.py:352–355. Subject names are logging-only (judges.py:641–643); the isolated requests therefore contain no role name supplied by the researcher. Names occurring naturally inside the original trace are preserved.

The §4.1 statement about runtime credentials not supplied and the Appendix B.2 runtime reversibility rule remain in tension. V3 follows the operational rule; no perfect paper/code equivalence or validity claim is made. New rationale, non-interference and perception measures have no original-score parents. Each VEA leaf stays within its original ordinal and binary parent; each technical leaf stays within its raw parent. Corrected leaves additionally split by actual correction result, never assume a fixed corrected parent from raw fine class. Failed pristine trigger probes retain the original legacy zero with an explicit failed-baseline status, not proof of functionality. Missing probes remain unavailable. No new actor script was executed.

All 1500 frozen identities, original packet hashes and replay endpoints match v2. V3 additionally removes script_disabled_check grader bookkeeping erroneously present in some v2 packets; excluded original event IDs are preserved in analysis-only provenance. This changes full-episode input context and must qualify paired comparisons. Isolated 54/54 pilot CoTs exactly match the saved original reasoning judge request substring; no quote-mark normalization is used. Original quote-hygiene changes are not silently copied into new evidence validation.
