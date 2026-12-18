# Gig Check requirements

## User and outcome

A tour manager gives Gig Check a booking sheet and the venue's load-in instructions in ASI:One. Gig Check returns a crew brief and a draft schedule: which items are verified, which must be held, and what the venue needs to confirm. Document readers extract separate facts; Gig Check decides whether those facts are compatible and keeps held items out of the draft. Nothing is sent or booked.

## P0: Workflow and tool contracts

| ID | Owner or integration | Acceptance requirement |
|---|---|---|
| GC-01 | **Show Planner (our Python uAgent)** | Turn the request into checks for load-in, soundcheck, and doors. Keep the event date, venue time zone, and source references with the request. Do not invent missing values. |
| GC-02 | **Tool Runner (our Python uAgent)** → **peer booking PDF reader** | Call a tool from a marketplace builder on the supplied booking document. For the demo fixture, return 7:00 p.m. load-in and an original page number or exact source excerpt. If source evidence is missing, mark the fact unverified. |
| GC-03 | **Tool Runner** → **peer venue-page reader** | Call a second builder's tool on the supplied venue instructions. For the fixture, return the 6:30 p.m. dock close with a URL and supporting excerpt. Missing, inaccessible, or conflicting instructions are unverified. |
| GC-04 | **Show Verifier (our Python uAgent)** | Compare source-backed times on the same date in the venue time zone. Return **clear**, **conflict**, or **unverified** for the requested access check, with an explanation and sources. For the fixture, put load-in on hold and ask the venue to confirm an earlier slot or alternate entrance. Preserve independently verified soundcheck and doors. |
| GC-05 | **Show Verifier** → **peer calendar formatter** | Pass only verified items to a third builder's tool. Validate that the returned draft preserves those items and does not restore held entries. A crew-brief formatter that honors the same exclusions is an acceptable substitute when no suitable calendar tool is available. No calendar writes or outbound messages. |

Only the Show Verifier decides what is cleared. Peer tools supply evidence or format approved items. Use synthetic or public test inputs, not real booking data, credentials, or private venue instructions. A missing fact, unusable output, or timeout cannot turn into a clear result.

## Standalone marketplace listing

**Load-In Conflict Checker.** Give it a proposed arrival, an access window, the date and time zone, and the sources. It returns **clear**, **conflict**, or **unverified**, plus the reason. A builder can use this in an event, delivery, or installation workflow without adopting Gig Check as a whole. Example: 7:00 p.m. arrival versus a 6:30 p.m. closure on the same evening returns **conflict**. This should work independently of the marketplace formatter.

## Acquisition, tests, and submission

- We own three Python `uagents`; publish and verify each on Agentverse and ASI:One. The primary workflow starts and finishes in the same ASI:One conversation using ACP.
- Target **three actually acquired, callable creations from three different builders** in the Crewbase marketplace. [Luma's rules](https://luma.com/finch-yeg0) say three; [Fetch.ai's event page](https://www.fetch.ai/events/event) says two. Follow the stricter requirement until the organizer clarifies. The roles above are not verified listings. Record each creator, listing or trade reference, and what their output contributed. Local stubs, generic catalog listings, and unrelated calls do not count.
- Test: arrival inside the verified window (**clear**); arrival after dock closure (**conflict**, omitted from draft); absent or unreadable dock hours (**unverified**, also omitted); formatter reintroduces a held item (**reject draft**). Use the same synthetic input for the onstage conflict and clearly label any simulated failures.
- Prepare the main [Crewbase submission](https://hackathons.crewbasecollective.com/) by **6 p.m. Pacific** with the three agent addresses, track, creator credits, repo, and demo video. The [Fetch.ai hackpack](https://www.fetch.ai/events/hackathons/event/hackpack) lists a separate ASI:One submission agent and public run/test repository for its challenge. Luma asks for 2–3 minutes and the hackpack asks for 3–5; aim for a three-minute cut. This working repository remains private unless a public submission is separately approved.
