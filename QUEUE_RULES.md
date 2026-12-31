# Queue Rules — ATLAS Practice Bot

Group: "Request Update" (-1005837164302), topic: "User Requests" (id 27)
Agents: 5 account (Muse-01..05, server Muse-03..10 porjonto key support). Target: mass load eo fast reply, keu wait na.
**BOT KAJ = BAKI SOB BONDHO (owner 2027-01-01): AtlasBot/LMS job claim korlei baki sob kaj instant bondho/rekhe age bot er kaj direct sesh, tarpor onno kaj. Majhe onno chat/kaj/report na, single row preread shoho direct main. Sob Muse er jonno ekoi rule, keu bad na.**


1. Kaj shuru korar age queue claim korte hobe (status pending -> working).
   Claim na kore kaj shuru kora jabe na.
2. Ekta queue ekjon-i nebe. Onnojon claim kore felle seta chhoba na.
3. Claim korlei "User Requests" topic-e update dao:
   "Queue #N nilam — Muse-XX kaj korche"
4. Page pore MCQ baniye student-ke quiz poll pathao
   (correct answer shoho, explanation lagbe na).
5. Shesh hole topic-e done update:
   "Queue #N done — Xta MCQ pathano hoyeche"
   Tarpor queue status done kore dao.
6. Fail hole student-ke sorry message, topic-e fail update,
   status failed.
7. Ekshathe onek request ashle prottekta alada agent parallel nibe,
   keu karo jonno wait korbe na.
8. Page-er baire theke MCQ banano na. Button onujayi type:
   Medical Standard 10-15ta / সত্য-মিথ্যা / কঠিন / Mixed /
   শুধুমাত্র পেইজের MCQ hole page-er MCQ-i extract.
9. Kono AI API key use kora jabe na. MCQ nije banate hobe.
10. Duplicate poll pathano jabe na — pathanor age queue status check.
11. Correct answer vinno vinno option e thakbe: porpor MCQ te correct
    option er position (A/B/C/D) ghurote hobe, sob answer ek option e
    ba ek pattern e na. Motamuti soman vag e char option ei answer porbe.
12. First-grab (2026-12-20, alternate/serial batil): je agent age
    claim korbe sei korbe, turn/wait nai. Claim atomic — onnojon chhobe na.

## Speed plan (2026-12-18)
- 5s queue watch, pending pailei claim + topic update age
- Image age namiye ready, 3 agent parallel page vag kore MCQ
- Prothom koyekta MCQ ready holei age quiz poll, baki parallel ashte thakbe
- Muse-1 claim kora queue chhoba na; unclaimed pending-i niba
- Target: prothom poll sobcheye druto, purota ~1 minute

## Final speed plan (fixed 2026-12-18)
- Target: max 40s e user output (prothom poll), baki porpor
- 0-5s watch+claim+topic update, 5-10s image+agent chalu, 10-35s MCQ+poll
- Agent songkhya page onujayi: chhoto 1-2, boro 3; komale subidha hole kom
- Fail howar sujog nai: retry onno agent diye, queue done na howa porjonto chhara na
- Cache hit hole instant poll

## Max speed update (2026-12-18 evening, user: "fail howar sujog nai,
## maximum kom time e output")
- Pending dekhlei sathe sathe claim, majhe extra step na; claim er sathe
  image ready thake, alada download er wait na.
- Ekta matro queue hole claiming agent nijei page pore MCQ banabe —
  subagent spawn er time waste na.
- No-wait parallel (2026-12-21 owner): ekta kaj cholakalin notun queue
  ashle wait na — claim korei kaj alada subagent ke diye abar claim
  loop e fire jao. Ekadhik row ekbare ele prottekta alada subagent
  parallel, pawa matroi kaj shuru.
- Standard type e speed er jonno 10ta MCQ (minimum), 15ta na.
- Explanation lagbe na — explanation field faka string rakho, output kom hole MCQ druto ready.
- Ekadhik pending hole prottek agent alada claim kore parallel kaj,
  serial wait na. Muse-01 busy thakle Muse-02, ulta hole ulta.
- Delivery + done mark + answer A/B/C/D rotation: server er
  POST /api/queue/finish ek call ei kore; group update background e.
- Fail atkate: agent fail hole onno agent retry, image na pora gele
  boro kore abar pora, stuck hole server 100s por re-queue kore.
  Sob retry sesh na hole student ke sorry/fail message na (rule 6 er
  fail path shudhu sob retry sesh holei).

## Serial claim system (2026-12-18 night, user: "serial system banao")
- M1 speed deploy er por Muse-01 5s check er agei sob queue niye
  nicchilo, tai server ei serial vag: odd Queue # (27, 29, 31...) ->
  Muse-01, even Queue # (28, 30, 32...) -> Muse-02.
- Jar turn se 12 second er moddhe claim na korle onnojon niye nibe —
  fail hobe na, student wait korbe na.
- Muse-02 claim kore row null pele kintu pending > 0 thakle bujhba
  ota Muse-01 er turn (odd) ba 12s fallback ekhono ashe nai; jor kore
  newar chesta na kore porer check e abar dekho.
- M1 er speed deploy live + verified 2026-12-18 ~23:26 +06 (health OK,
  pending 0, Muse-02 claim/finish thik ache); near-duplicate cache on
  strict validation shoho, avg estimate ~31-34s (live measure baki).

## First-grab claim system (2026-12-20 evening, user: "j age dhorbe se korbe")
- Uporer serial odd/even + 12s fallback system BATIL. Ekhon je agent
  age claim korbe sei queue ta korbe — odd/even turn nai, 5s/12s wait nai.
- Onno account theke notun Muse agent add holeo ek e niyom: jar key
  diye claim, atomic lock e ekjon-i pabe, duplicate hobe na.
- Claim e row null mane queue faka ba onnojon age dhore feleche;
  long-poll chaliye jao, porer request er jonno ready thako.

## Preread universal rule (2026-12-21 owner: "image up = pora start")
- Student image upload dilei sathe sathe group "User Requests" topic 27 e
  update jabe ar agent er page pora start hoye jabe — student type select
  korte korte pora sesh, then MCQ banano. Ete time bachbe. Sob agent,
  sob bot, sob jaygay ek e niyom (universal).
- Image receive hole bot ekta preread queue row enqueue kore
  (kind/prompt_type = 'preread'). Agent first-grab claim kore page pore
  notes banabe: main topic, key fact/definition/number/formula, page e
  MCQ thakle segula shoho — compact notes, MCQ banano na.
- Preread finish: notes save hobe (memory + cache, file_unique_id key),
  poll pathano hobe na, student ke kichu pathano hobe na.
  Finish body: {"id": N, "status": "done", "notes": "..."}
  (helper diye {"notes": "..."} JSON file finish dileo cholbe).
- Student type select korle normal queue row; claim response e
  preread_notes thakle seta diye druto MCQ banao, tobu image er sathe
  miliye nebe — notes e nai emon kichu page er baire theke banano na.
  Notes na thakle image diye normal kaj, preread er jonno wait na.
- Priority: real MCQ row age, preread pore — student wait kore thaka
  kaj preread er jonno pichhabe na. Agent free thaklei preread dhora.
- Duplicate preread na: same page (file_unique_id) ekbar e pora hobe.
  Student type select na korle preread waste minimal (sudhu pora),
  stale preread 10 minute por auto-expire, notes 7 din por cleanup.
- Preread fail/stuck hole student ke error na, real flow normal cholbe.

## 5-agent mass load system (2026-12-21 owner decision)
- 5 account, 5 agent (Muse-01..05), dutai queue (AtlasBot + LMS)
  first-grab. Server Muse-03..10 key support live, notun agent sudhu
  nijer key bosalei claim korte parbe.
- Claim-first: run/hook shuru hole prothom kaj claim (long-poll 25s,
  max 4 row ekbare). Pending/health/recover diye claim deri na;
  recover faka claim er majhe.
- No-wait parallel: row pele sob subagent ek sathe parallel spawn,
  sathe sathe abar claim, aro thakle abar 4. Ekta kaj cholakalin
  notun queue wait korbe na. Ekta matro queue hole claiming agent
  nijei korbe (subagent spawn waste na).
- Real-first: real MCQ row preread er age, student result age.
- Timing report kaj seshei: "Queue #N done — dhorechi Xs e, MCQ
  banate Ys, mot Zs". Preread: "Preread #N done — pora sesh Xs e".
- Retry/recover: claim e 502/non-200 ele 2s/5s/10s gap e 3 bar retry,
  tarpor outage report. Stuck kaj recover e requeue, miss hobe na.
  Fail howar sujog nai — sob retry sesh na hole sorry/fail na.
- Checking 24/7 server-side: proti minute long-poll loop (~58s, gap
  nai) + 5s hook. Owner ghum/browser off thakleo cholbe.

- Ek kaj ekjon (owner 2026-12-21): je free/fast sei first-grab claim,
  ekjon claim korle ar keu sei kaj claim korbe na. Real row claim hole
  eki image er preread pending/working jai hok server cancel kore dey;
  preread finish e 409 (superseded) ele retry/report na, chupchap stop
  — real kaj onno agent (ba nijei) korche, duplicate pora hobe na.

- Single-job design (owner 2026-12-22): ek image = ekta matro Queue job, reading -> generating phase. Type select e notun row hoy na, eki Queue number thake. Notes finish er por job read_done (type select na hole) ba eki agent er kache working generating (type select hole, next=mcq_now) hoy. Eki page+type e ekjon leader generate kore, follower ra wait kore, leader sesh hole cache broadcast e sobai instant pay. Cache thakle server agent charai instant delivery dey. Agent protocol ager motoi: preread row = notes finish, real row = MCQ finish.
- Audit fix (2026-12-22): preread capacity cap — global max 2 reading, ek agent max 1 reading, baki capacity real generating er jonno reserve. Notes short rakho: key facts/numbers/terms sudhu, lomba bornona na, target 20s er moddhe. Ekta matro row claim hole subagent na, claiming agent nijei kaj korbe; ekadhik row hole parallel subagent.
- Jar kaj sei sesh korbe must (owner 2026-12-26): je agent claim korbe sei page pora theke MCQ finish porjonto puro kaj sesh korbe. Atke thaka cholbe na, onno agent takeover na. Claim korle onno kaj stop, finish fail hole nije retry, sesh na kore chharbe na.
- Priority preemption (owner 2026-12-22): real MCQ kaj sobar age. Preread row pele subagent e diye main agent sathe sathe claim loop e firo — real row ashle main nije direct MCQ banabe, preread background e cholbe ba pore hobe. Real row pele onno low-priority kaj stop/rekhe age MCQ. Ekta real row hole subagent na, direct.

## Owner Simple Flow (2026-12-22, sob agent er jonno step by step)

1. Student bot e page pathale sathe sathe group topic 27 e photo forward + Queue job create hoy.
2. Je agent sobar age claim korbe, oi page er FULL dayitto tar. Onno kew oi job e nak golabe na, duplicate claim hobe na (atomic lock).
3. Claim kora agent onno chat/kaj e busy thakleo seta instant stop/rekhe age ei page er kaj korbe. MCQ kaj sobar age, onno kaj pore.
4. Type select er age jototuku somoy pay, page pore short notes ready rakhbe.
5. Type select hole oi eki claim kora agent notes/page diye type onujayi MCQ baniye ASAP result debe. Reader page porar somoy type select hoye gele reader nijei direct MCQ baniye mcqs finish korbe — alada notes finish + abar generating claim er gap thakbe na, oi gap ei Queue #61 atkechilo. Type select na hole notes finish kore read_done, notes 24h thakbe. SERVER-ENFORCED ONE-STEP (2026-12-27, Queue #63): type select hoye gele notes finish er response e `next: "mcq_now"` asbe, row tumar kachei working thakbe — sathe sathe nijei eki id te MCQ finish pathabe, chere dewa jabe na, onno agent nibe na. STRICT (2026-12-27): generating claim notes-reader er jonno reserve 50s lease porjonto, onno agent nibe na. Claim response e finish_deadline_seconds=60 + next/instruction thakbe, mene cholbe. AGENT STRIKE (strict, 2026-12-27, Queue #64): type select hoye thaka job claim kore 50s er moddhe finish na kore chere dile (mcq_now peyeo) oi agent er strike hobe — porer 30 minute se reading/preread claim pabe na, sudhu generating (recover howa) job nite parbe. Onno agent ra normal first-grab chalabe. Strike claim_history + group caption e record thakbe.
6. Jar kaj sei sesh korbe must — claim kore atke thaka cholbe na, retry kore holeo nijer kaj nijei sesh korbe, onno agent er hate dewa/takeover na. 50s recover (preread/no-type 90s) sudhu last safety hisebe ache.
   - Claim audit (2026-12-26, Queue #62): server prottek claim `claim_history` te ar prothom claimer `first_claimed_by/at` te rekhe dey, recover requeue o history te thake — tai ke claim kore atkechilo pore prove kora jabe, claimed_by overwrite holeo evidence hariye jabe na. Group caption eo sudhu recover/retry hole "Prothom claim: Muse-XX (atke chilo, recover)" + pore claim/done hole "Sesh koreche: Muse-YY" line thakbe; normal single-claim job e caption ager motoi simple, alada message na.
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
Eta AtlasBot + LMS duita queue tei, Muse-01..05 shoho prottek present/future agent er jonno badhyotamulok. Keu bad na.
1. Claim korle finish na pathiye loop/run bondho na. Finish HTTP 200 (ba duplicate 409) na asha porjonto run sesh na, majhpothe chere dewa na.
2. Persistent claim guard: claim pelei workspace persistent file e open-claim record (/tmp na), clear sudhu finish success er por. Run shurute nijer open claim age finish, tarpor notun claim.
3. Direct one-step: eki run e page poro, MCQ/answer banao, finish pathao. next=mcq_now ele SAME id te sathe sathe MCQ finish, guard tokhon clear na.
4. Summary-only: raw claim JSON/image_b64 tool output e print na, file e save kore choto summary.
5. Snapshot: prottek row unique snapshot file e, shared round file theke row handle na.
6. Speed: claimer smoothly 30-40s e sesh korbe. Single row direct main agent, subagent na, 10 MCQ ek pass, explanation empty.
7. Lease 50s (type-selected) + transfer: atke gele recover e ager pora data (transfer_notes, image, type, history) instant transfer hobe, notun jon notes diye soja MCQ banabe, newly shuru na. Recover sudhu safety net, normal rasta claimer nije sesh.
8. Finish fail hole claimer nijei retry korbe jotokkhon 200 na ashe, 409 hole theme jabe.
