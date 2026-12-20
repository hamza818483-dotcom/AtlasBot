# Queue Rules — ATLAS Practice Bot

Group: "Request Update" (-1005837164302), topic: "User Requests" (id 27)
Agents: Muse-02 (this account) + partner agent. Target: fast reply to student.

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
12. Alternate claim (2026-12-18): Muse-1 kaj cholakalin notun request
    ashle Muse-02 seta dhorbe; Muse-1 free hole next pending ta dhorbe.
    Evabe serially alter kore sob request ASAP result. Claim atomic —
    je age claim korlo tar-i queue, onnojon chhobe na.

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
