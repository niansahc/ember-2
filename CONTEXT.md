# Ember-2

Ember-2 is a local, private personal intelligence system. This file fixes one word per concept for conversations and memory, so code, ADRs and plans say the same thing.

## Language

### Conversations

**Conversation**:
A titled thread of exchanges, optionally in a project.
_Avoid_: session, chat

**Turn**:
One side of a conversation: a user turn (what the user sent, exactly as sent) or an assistant turn (Ember's reply).

**Exchange**:
A user turn plus everything Ember does in response to it.
_Avoid_: turn, round, completion

**Exchange outcome**:
How an exchange ended when it stored no assistant turn: failed (Ember could not produce or save a reply) or interrupted (the client disconnected before the reply was stored).
_Avoid_: turn outcome, error turn

**Retry**:
An exchange whose user turn repeats the user turn of the exchange just before it, when that exchange stored no assistant turn.
_Avoid_: regenerate

**History**:
A conversation's turns as the user sees them on reload.
_Avoid_: transcript

### Web search

**Search failure**:
A turn where a web search was triggered and gave the model no usable result: the request failed, every engine was blocked, nothing came back, or every hit was rejected as irrelevant or filtered out.
_Avoid_: search error, search outage

**Search note**:
Ember's fixed note to the model when a search failure leaves it with no retrieved content. It states the status and a reason category. The user never sees it.
_Avoid_: status block, search notice, error message

**Search disclosure**:
The fixed line Ember prepends to the reply when the search was unavailable, so the user knows the answer did not come from a search. The user sees it; the model does not write it.
_Avoid_: search warning, search banner

**Search offer**:
Ember asking the user whether to run a web search. Only Ember's code makes one, with fixed text that names the web; the model never does. There are two kinds: the ask-first offer, which replaces the reply when autonomous search is off and the message needs current information, and the **Repeat-search offer**.
_Avoid_: search prompt, search confirmation

**Repeat-search offer**:
A **Search offer** made after a web search ran and failed for a reason a repeat could fix: every engine blocked, a timeout, or a request error. It replaces the reply when the failed search was the one a **Confirmation** ran, and is added to the end of the reply after any other failed search. A search that found nothing, or whose hits were all rejected as irrelevant or filtered out, gets none, because a repeat would return the same result.
_Avoid_: retry offer

**Pending search**:
A **Search offer** waiting for the user's answer. It holds the user's own text, which is what the search sends if the user confirms. In the vault it is a state record (code name `pending_confirmation`); in a conversation with the vault off, Ember holds it in its process for a limited time and never writes it to disk. The user's reply resolves it, whatever the reply says; a message with an image, or a **Search clarification**, resolves it without searching its text.
_Avoid_: pending confirmation, pending offer

**Confirmation**:
A user turn that says yes to a **Pending search**: it starts with an affirmative ("yes", "sure", "go ahead") and then holds nothing more, only polite elaboration ("yes, that would be great"), or a **Follow-up**. A negation declines. Any other reply is a new request: it resolves the **Pending search**, whose text is not searched. A message with an image is never a confirmation.
_Avoid_: acceptance, approval

**Follow-up**:
New content in a **Confirmation**, after a connector (but, and, also, then, so) or as a question ("yes, what about the weekend?"). The confirmed search sends only the text of the **Pending search**, and the model receives that text plus the follow-up. A follow-up is never sent to the search engines and gets no search of its own.
_Avoid_: remainder, add-on

**Search clarification**:
Ember's fixed reply "What would you like me to search for?" when the user asks for a web search without saying what to search ("google please", "look it up"). The user's next message is the search content and is searched. A clarification supersedes an older **Pending search**. If the exchange that carries the search content ends unanswered, the clarification still stands, unless a newer offer or clarification was made in the conversation while that exchange ran.
_Avoid_: B2, bare-marker reply

### Generation

**Turn thinking**:
Whether the model reasons before it writes an assistant **Turn**. The user switches it on or off; it is off by default. It applies only to generating the reply, never to Ember's other model calls (review, classification, extraction, reflection). A cloud model, or a model without thinking support, is not affected.
_Avoid_: reasoning mode, think mode

### Grounding

**Evidence**:
What Ember may rely on when it states something about the user: vault records, state, tasks, reflections, and the user's own turns, including the current message. Web results are evidence for claims about the world, not for claims about the user. Ember's own earlier replies are never evidence.
_Avoid_: retrieved context, grounding context

**Personal claim**:
A statement in Ember's reply that gives a specific fact about the user or their life (a name, date, number, place or event), or says the user said or did something. A reading of the user's mood and a generalization about their habits are not personal claims.
_Avoid_: factual claim, unsupported claim

## Relationships

- A **Conversation** has many **Exchanges**, in order. It is created with its first user **Turn**, so Ember never creates an empty one.
- An **Exchange** has exactly one user **Turn** and at most one assistant **Turn**.
- An **Exchange** has one exchange id, which is also the response id the client receives. Its **Turns** and its **Exchange outcome** carry it.
- Every stored user **Turn** ends in exactly one assistant **Turn** or exactly one **Exchange outcome**, unless Ember's process dies mid-exchange.
- Ember saves a reply before sending any of it. If the save fails, the user gets a storage error instead of the reply.
- A user **Turn** keeps what the user sent, exactly as sent. Ember adds nothing to it, and images are counted, not kept.
- Ember's own notes to the model (task, timer and search notes) never enter a user **Turn**, and nothing Ember works out about the user reads them.
- **History** shows every stored **Turn** in order, except that a user **Turn** and its **Retries** appear once. It never shows an **Exchange outcome**, and the vault keeps every **Exchange**.
- Retrieval and reflection share one filter and see only the **Turns** that pass it. Only **History** shows every **Turn**.
- Every **Search offer** comes from Ember's code, and every **Pending search** was offered: there is none without a **Search offer** in one of Ember's replies.
- **Turn thinking** is read once when an **Exchange** starts; a change applies from the next **Exchange**.

## Example dialogue

> **Dev:** "The model server was down, so Ember never replied. How many turns did that exchange produce?"
> **Domain expert:** "One. The user turn was stored when the message arrived. There is no assistant turn, because Ember never replied, so the exchange outcome is failed."
> **Dev:** "The user pressed Try again and it worked. What does **History** show after a reload?"
> **Domain expert:** "The message once, then the reply. The vault holds two exchanges: the failed one with its outcome, and the retry with its assistant turn."
> **Dev:** "The user closed the tab while the reply was still appearing. What is stored?"
> **Domain expert:** "The whole reply. Ember stores the reply before any of its text is sent, so that exchange already has its assistant turn and gets no outcome. Had the tab closed before the reply was stored, the exchange would end interrupted."
> **Dev:** "What does the user turn hold when someone sends only a photo?"
> **Domain expert:** "Empty text and an image count of one. The photo itself is not kept."

## Flagged ambiguities

- "turn" was used both for one side and for the pair (the plan's `turn_id`; "two records per turn" in the TDD). Resolved: a **Turn** is one side; the pair is an **Exchange**.
- "what the user typed" (plan decision A) is not what the client sends: the UI adds a note to the text when documents are attached, and the backend fills image-only messages with a placeholder sentence for the model. Resolved: a user **Turn** is what the client sent, unchanged by Ember.
- "regenerate" (UI code) re-sends the last user message whether or not its exchange has a reply, and "Try again" on the error bubble is the same call. Resolved: only a re-send after an exchange with no assistant turn is a **Retry**; regenerating after a reply is an ordinary new **Exchange**.
- "stop" (the UI's stop button) is not "interrupted". Today the stop button only stops the display; the request keeps running and Ember stores the whole reply. Resolved: only a client disconnect interrupts an **Exchange**.
- "session" meant three things: the storage and wire name for a **Conversation** (`session_id`, `X-Session-ID`, `memory/session/`), the UI login session in ADR-012, and an eval flag (`X-Test-Session`). Resolved: the thread is a **Conversation**. Code names and existing feature names, such as session reflection, stay as they are.
- "retry" meant both a re-sent exchange (a **Retry**) and offering to repeat a failed web search (the code's `RETRY_OFFER_RESPONSE`). Resolved: a **Retry** is the re-sent exchange; the offer to search again is a **Repeat-search offer**.
