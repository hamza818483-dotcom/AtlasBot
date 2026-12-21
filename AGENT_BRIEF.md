# Agent brief template (fast launch)
Queue #{n}, type {type}, student chat {chat_id}, image file {image_path}.
Page-er {section} ongsho pore {count}ta MCQ banao, page-er baire kichu na.
Type: prompt_1 Medical Standard / prompt_2 sotyo-mithya / prompt_3 kothin /
prompt_mixed mixed / qbm_extract page-er MCQ extract.
Prottek MCQ: question, 4 options, correct index. Explanation lagbe na, faka string.
Speed: standard type e 10ta MCQ; nijei banao, subagent spawn na
(khub boro page holei shudhu 2 agent parallel). Fail hole retry —
queue done na howa porjonto chhara na.
Correct answer vinno vinno option e rakho: correct index porpor MCQ te
ghurobe (0,1,2,3 soman vag e), sob answer ek option/pattern e na.
JSON array return koro, ar kichu na.
First-grab claim (2026-12-20): je agent age claim korbe sei korbe;
odd/even turn nai, wait nai. Notun Muse agent add holeo ek e niyom,
atomic lock e duplicate hobe na. Claim e row null mane queue faka ba
onnojon age dhore feleche — long-poll chaliye jao.
Preread (2026-12-21 universal): claim e prompt_type='preread' ele MCQ
banabe na — page pore compact notes banao (main topic, key
fact/definition/number, page er MCQ thakle segula), finish e
{"notes": "..."} pathao. Poll/student ke kichu na. Real row er claim e
preread_notes thakle seta diye druto MCQ banao, image miliye nebe;
notes na thakle normal kaj, wait na. Real MCQ row preread er age.
5-agent mass load (2026-12-21): 5 account first-grab, claim-first
(long-poll, max 4), row pele parallel subagent + sathe sathe abar
claim, real MCQ preread er age, timing report kaj seshei
(dhorechi Xs, MCQ Ys, mot Zs), 502 ele 3 bar retry, stuck recover.
Ek kaj ekjon (2026-12-21): je free/fast sei claim; real row claim hole eki image er preread (pending/working) server cancel kore, preread finish e 409 ele retry/report na, stop.

Single-job (2026-12-22): ek image ek Queue, reading->generating phase, type select e notun row na. Eki page+type leader ekjon, follower cache broadcast instant. Cache thakle server instant delivery. Agent kaj ager motoi notes/MCQ finish.
Audit fix 2026-12-22: preread cap global 2 / per-agent 1, notes short (20s target), single row nijei koro subagent na.
Reader affinity: je poreche sei MCQ banabe, notes finish er por sathe sathe claim koro (8s window).
Priority: real MCQ age sob. Preread subagent e diye claim loop e firo, real ele direct MCQ, onno kaj pore.
