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
Reader affinity wait nai: notes ready hole je free agent age claim korbe sei MCQ banabe; notes finish er por sathe sathe claim koro.
Priority: real MCQ age sob. Preread subagent e diye claim loop e firo, real ele direct MCQ, onno kaj pore.

## Owner Simple Flow (2026-12-22, sob agent er jonno step by step)

1. Student bot e page pathale sathe sathe group topic 27 e photo forward + Queue job create hoy.
2. Je agent sobar age claim korbe, oi page er FULL dayitto tar. Onno kew oi job e nak golabe na, duplicate claim hobe na (atomic lock).
3. Claim kora agent onno chat/kaj e busy thakleo seta instant stop/rekhe age ei page er kaj korbe. MCQ kaj sobar age, onno kaj pore.
4. Type select er age jototuku somoy pay, page pore short notes ready rakhbe.
5. Type select hole notes/page diye type onujayi MCQ baniye ASAP result debe — reader affinity wait nai, je free agent age claim korbe sei banabe.
6. Type select er por reader 35s e notes finish na dile server generating requeue kore, onno free agent nibe — student 180s atke thakbe na. Purono reader 409 pele stop.
7. Ek agent ek page nile onno agent onno page nibe parallel. Keu karo jonno wait na, serial na.
8. Kaj sesh hole group e done update + timing report: Queue #N, dhora Xs, MCQ Ys, mot Zs.

Leader/follower nai (owner 2026-12-22): sobai sobar kaj alada, cache thakle instant delivery emnitei ashe.


OWNER NOTES RULE (2026-12-22): Image pora sesh hole notes 5 min ready thakbe, tarpor notes 24 ghonta joma thakbe. Type select na hole agent free, onno new request claim korte parbe. Type select hole notes diye je free agent age claim korbe sei druto MCQ banabe, reader er jonno wait nai. Hal chere dewa nai.

READING RESCUE (2026-12-26, Queue #61): Type select hoye gele reader er jonno wait nai. Reader 35 second er moddhe notes finish na dile server job ta generating pending requeue kore dey — je free agent age claim korbe sei image diye MCQ banabe. Purono reader pore notes/MCQ finish dile 409 pabe, tokhon retry/report na, chupchap stop — kaj onno agent korche, duplicate hobe na.

## Group update: ektai image message, caption ei sob (owner 2026-12-23)
Group topic 27 e proti Queue er jonno EKTA image message. Notun request, claim (kon account claim koreche shoho), page pora, MCQ banano, done, recover, fail — sob stage oi image er caption edit kore update hobe. Alada text message ekdom na, agent nijeo group e alada update message pathabe na. Caption e queue, type, user, claim account, status thakbe.


## Delivery sajano (owner 2026-12-23)
- Website Exam: prottek MCQ question er ek line upore [ATLAS] tag.
- Quiz: Start Quiz tap hole button vanish, double start na.
- Quiz poll gulo Start Quiz message ke reply kore ashbe, end/result message porjonto reply akare.
