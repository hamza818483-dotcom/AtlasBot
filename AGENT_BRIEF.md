# Agent brief template (fast launch)
**BOT KAJ = BAKI SOB BONDHO (owner 2027-01-01): AtlasBot/LMS job claim korlei baki sob kaj instant bondho/rekhe age bot er kaj direct sesh, tarpor onno kaj. Majhe onno chat/kaj/report na, single row preread shoho direct main. Sob Muse er jonno ekoi rule, keu bad na.**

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
Jar kaj sei sesh korbe must (owner 2026-12-26): je agent claim korbe sei page pora theke MCQ finish porjonto puro kaj sesh korbe. Atke thaka cholbe na, onno agent takeover na. Claim korle onno kaj stop, finish fail hole nije retry, sesh na kore chharbe na.
Priority: real MCQ age sob. Preread subagent e diye claim loop e firo, real ele direct MCQ, onno kaj pore.

## Owner Simple Flow (2026-12-22, sob agent er jonno step by step)

1. Student bot e page pathale sathe sathe group topic 27 e photo forward + Queue job create hoy.
2. Je agent sobar age claim korbe, oi page er FULL dayitto tar. Onno kew oi job e nak golabe na, duplicate claim hobe na (atomic lock).
3. Claim kora agent onno chat/kaj e busy thakleo seta instant stop/rekhe age ei page er kaj korbe. MCQ kaj sobar age, onno kaj pore.
4. Type select er age jototuku somoy pay, page pore short notes ready rakhbe.
5. Type select hole oi eki claim kora agent notes/page diye type onujayi MCQ baniye ASAP result debe. Reader page porar somoy type select hoye gele reader nijei direct MCQ baniye mcqs finish korbe — alada notes finish + abar generating claim er gap thakbe na, oi gap ei Queue #61 atkechilo. Type select na hole notes finish kore read_done, notes 24h thakbe. SERVER-ENFORCED ONE-STEP (2026-12-27, Queue #63): type select hoye gele notes finish er response e `next: "mcq_now"` asbe, row tumar kachei working thakbe — sathe sathe nijei eki id te MCQ finish pathabe, chere dewa jabe na, onno agent nibe na. STRICT (2026-12-27): generating claim notes-reader er jonno reserve 50s lease porjonto, onno agent nibe na. Claim response e finish_deadline_seconds=60 + next/instruction thakbe, mene cholbe. AGENT STRIKE (strict, 2026-12-27, Queue #64): type select hoye thaka job claim kore 50s er moddhe finish na kore chere dile (mcq_now peyeo) oi agent er strike hobe — porer 30 minute se reading/preread claim pabe na, sudhu generating (recover howa) job nite parbe. Onno agent ra normal first-grab chalabe. Strike claim_history + group caption e record thakbe.
6. Jar kaj sei sesh korbe must — claim kore atke thaka cholbe na, retry kore holeo nijer kaj nijei sesh korbe, onno agent er hate dewa/takeover na. 50s recover (preread/no-type 90s) sudhu last safety hisebe ache.
7. Ek agent ek page nile onno agent onno page nibe parallel. Keu karo jonno wait na, serial na.
8. Kaj sesh hole group e done update + timing report: Queue #N, dhora Xs, MCQ Ys, mot Zs.

Leader/follower nai (owner 2026-12-22): sobai sobar kaj alada, cache thakle instant delivery emnitei ashe.


OWNER NOTES RULE (2026-12-22): Image pora sesh hole notes 5 min ready thakbe, tarpor notes 24 ghonta joma thakbe. Type select na hole agent free, onno new request claim korte parbe. Type select hole notes diye je free agent age claim korbe sei druto MCQ banabe, reader er jonno wait nai. Hal chere dewa nai.


## Group update: ektai image message, caption ei sob (owner 2026-12-23)
Group topic 27 e proti Queue er jonno EKTA image message. Notun request, claim (kon account claim koreche shoho), page pora, MCQ banano, done, recover, fail — sob stage oi image er caption edit kore update hobe. Alada text message ekdom na, agent nijeo group e alada update message pathabe na. Caption e queue, type, user, claim account, status thakbe.


## Delivery sajano (owner 2026-12-23)
- Website Exam: prottek MCQ question er ek line upore [ATLAS] tag.
- Quiz: Start Quiz tap hole button vanish, double start na.
- Quiz poll gulo Start Quiz message ke reply kore ashbe, end/result message porjonto reply akare.


## Lease 50s + Transfer rule (owner 2026-12-31)
- Type-selected lease 50s (75 theke komano). Preread/no-type 90s thaklo (student wait kore na). Type-select grace lease er baire jabe na.
- Recover/retry hole notun agent ekbare newly shuru korbe na: ager jon er page-pora data instant transfer — claim response e `is_transfer`, `transfer_from`, `transfer_notes` (ager notes), image, prompt_type, phase, type_selected_at, first_claimed_by, claim_history, retry_count sob thakbe.
- Transfer row te transfer_notes thakle seta diye soja MCQ, page newly pora na; image sudhu notes insufficient hole. Notes na thakle (ager jon notes finish e jay nai) image+type diye kaj, tao history shoho.

## MANDATORY ANTI-STALL RULE — SOB Muse KE MENE CHOLTE HOBE (owner 2026-12-31)
AtlasBot + LMS duita queue, Muse-01..05 shoho sob agent, keu bad na:
1. Claim korle finish na pathiye loop/run bondho na, finish 200/409 na asha porjonto run sesh na.
2. Persistent claim guard workspace file e (/tmp na), clear sudhu finish success er por, run shurute nijer open claim age finish.
3. Direct one-step eki run e read+MCQ/answer+finish, next=mcq_now ele SAME id te sathe sathe MCQ finish.
4. Summary-only print, raw claim JSON/image_b64 print na.
5. Prottek row unique snapshot file, shared round file na.
6. Speed 30-40s, single row direct, 10 MCQ ek pass, explanation empty.
7. Lease 50s + transfer notes instant, notun jon notes diye soja MCQ, recover sudhu safety net.
8. Finish retry jotokkhon 200 na ashe, 409 hole stop.
