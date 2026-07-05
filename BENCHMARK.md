# Benchmarking & Design Justification

This document records the market analysis that preceded the design of the URL shortener and
explains, in depth, why each significant decision was made. It is deliberately written in
continuous prose rather than terse bullet points, because the purpose here is not to list
conclusions but to make the reasoning legible: a reviewer should be able to follow how a
deliberately vague brief was turned into a concrete, defensible product. Where a claim rests
on external research, the source is named inline so the reasoning can be audited.

## 1. Why benchmark at all, and how it was done

The exercise asks for a URL shortener with intentionally loose requirements, which means the
implicit test is not whether one can wire three FastAPI endpoints together but whether one can
exercise product judgement: deciding what matters, what does not, and being able to defend the
boundary. Before writing any code it was therefore more valuable to spend time understanding
what mature shortening services actually do, which of their features carry real user value,
and which of those are realistic to deliver within a three-hour box while still leaving the
architecture open to evolve. The method was a focused survey of the current market leaders and
their public feature sets, cross-referenced across several independent comparisons rather than
a single vendor's marketing page, so that the picture reflects consensus rather than any one
provider's self-description. The services examined were Bitly, TinyURL, Short.io and Dub,
chosen because between them they span the full spectrum from the minimalist,
sign-up-free tool to the enterprise link-management platform.

## 2. What the market actually offers

Reading across the comparisons from Zapier, Buffer, Bitly's own analyses and the Efficient App
reviews, a fairly stable feature taxonomy emerges, and it is worth walking through it because
each layer implies a different level of product ambition. At the base sits the irreducible
core that every service provides without exception: taking a long URL and returning a shorter
one that redirects to it. This is genuinely commoditised; as Zapier's reviewers put it plainly,
every tool they tested could perform the basic transformation, so the shortening itself is
never the differentiator. What separates the products is everything layered on top.

The first layer above the core is analytics, and this turns out to be the true centre of
gravity of the category rather than a peripheral nicety. The modern entrant Dub, which launched
in late 2022 and is open source, built its reputation specifically on the depth and clarity of
its click tracking, to the point that independent reviewers describe its analytics as a
dramatic improvement over the incumbents, whose dashboards they characterise as clunky and, in
Bitly's case, not even updated in real time. The lesson embedded in that market reaction is
important for scoping this project: in a shortener, analytics done well is the product, not an
add-on, because the reason a creator chooses to route a link through a shortener at all is
usually to measure it. A tool that shortens but measures poorly is competing only on
convenience, which is exactly the ground on which the free, no-account TinyURL already wins.

The second layer is what might be called redirect intelligence, meaning the redirect stops
being a dumb forward and becomes a decision. Dub, Short.io and Bitly all offer variants of
geo-targeting and device-based redirection, so that the same short link can send an Android
user to a Play Store listing and a desktop user to a website, or route visitors to a
country-specific page. Dub layers on top of this the ability to customise link previews, which
several reviewers single out as unusual in the category. These features are powerful but they
are also where complexity and configuration burden begin to accumulate, and they presuppose an
audience that is running sophisticated campaigns.

The third layer is link governance and safety controls: password-protected links, links that
expire, the ability to deactivate a link, and the branding controls (custom domains, custom
slugs, white-labelling) that let an organisation present links under its own name rather than a
generic domain. Short.io leans into custom domains as its distinguishing free-tier offer, while
Bitly positions its domain and permission controls as enterprise infrastructure. Expiry in
particular is notable because it is both cheap to implement and genuinely useful, which is why
it recurs across the paid tiers of essentially every provider.

The fourth layer is the developer and operations surface: bulk creation through CSV upload or
API, programmatic access via a documented API, QR-code generation, and UTM management. Bitly
supports bulk creation through its API and through CSV and XLSX uploads, Short.io emphasises API
access and automation for teams that create links at scale, and QR generation has become table
stakes to the point that even Bitly's otherwise threadbare free tier bundles it. UTM handling
sits at the boundary between analytics and link creation, because appending campaign parameters
is how the downstream analytics become meaningful in the first place.

Sitting underneath all of these layers, and rarely marketed because it is invisible until it
fails, is reliability. The single most instructive event in the recent history of the category
is Google's decision to shut down goo.gl: link creation ended years earlier, and in August 2025
Google terminated redirect support for inactive links entirely. Bitly's analysis of the fallout
frames this as a lesson in how much reliability and link persistence matter, and that framing is
correct. A shortened link is a promise that a short string will forever resolve to a
destination, and when that promise is broken every place the link was ever embedded silently
breaks with it. This is the layer that a chaos-engineering perspective cares about most, and it
is conspicuously the one that the feature-comparison articles spend the least time on, precisely
because it is a property of operations rather than a checkbox on a pricing page.

## 3. The strategic reading of the landscape

Standing back from the taxonomy, the market resolves onto two axes rather than a single ranking.
The first axis runs from simplicity to depth. At the simple end, TinyURL wins by asking nothing
of the user, offering shortening without an account and with only rudimentary analytics, which
is exactly right for someone who wants a shorter string and nothing more. At the deep end,
Bitly and Dub compete on rich measurement, targeting and governance for users running
deliberate campaigns. The second axis runs from marketing-oriented to developer-oriented. Bitly
is a marketing and enterprise platform whose value proposition is a dashboard and integrations;
Dub is developer-first and open source, and its custom-domain-centric model is repeatedly
described as appealing more to technical users than to non-technical marketers. Short.io sits
awkwardly between the two, strong on raw link volume and custom domains but repeatedly criticised
for analytics that reviewers found unusable, which is a useful cautionary example: breadth of
features does not compensate for weakness in the one capability the category exists to provide.

The practical conclusion drawn from this reading is that a small project cannot and should not
try to occupy the whole map. The winning move is to pick a defensible position deliberately.
For a three-hour exercise attached to a chaos-engineering role, the position chosen is the
developer-oriented, depth-over-breadth quadrant, with an unusual and role-appropriate emphasis
on the invisible reliability layer that the commercial comparisons neglect. In other words, the
project competes not by matching Bitly's feature count but by demonstrating that the core
contract is measured, observable and resilient.

## 4. From market insight to project scope

Each scoping decision in the accompanying DESIGN.md can be traced back to a specific observation
from the benchmark, and making those links explicit is what turns the scope from arbitrary into
argued.

The decision to treat the redirect as the critical path and to make click recording a
best-effort background operation follows directly from the reliability lesson of goo.gl and from
the observation that the redirect is the promise the entire product exists to keep. If analytics
and redirection were coupled, a fault in the less important subsystem could break the more
important one, which is precisely the failure mode a chaos engineer is paid to prevent. By
recording clicks outside the response path, the design guarantees that a visitor is redirected
even when the analytics subsystem is failing, and the project makes this guarantee testable
rather than rhetorical by shipping a fault-injection toggle in the service layer together with
a test. It is worth being honest about what that test proves: because background tasks run
after the response is sent, part of the guarantee comes from the framework itself, and the
test's real job is to act as a regression guard against anyone coupling analytics back into
the response path, where a naive synchronous implementation would fail it. The substantive
resilience claim is made on latency instead — injected slowness in the analytics path must
leave redirect latency flat — which is fault isolation demonstrated as a measurable property
rather than as a slogan.

The decision to prioritise analytics quality within the modest scope available, exposing not
just a raw click count but click timelines and referrer breakdowns, follows from the market's
clearest signal: that analytics is the true centre of the category and that services which
neglect it lose regardless of how many other features they accumulate. The project cannot match
Dub's dashboard in three hours, but it can ensure that the analytics it does record are
coherent, privacy-conscious and worth exposing.

The decision to include expiry, QR generation and UTM preservation as the selected extras,
rather than any others, follows from noticing which features recur across the
market because they are simultaneously cheap to build and genuinely valued. Expiry is nearly
free and adds a meaningful state and status code to the system. QR generation is a few lines
against a mature library yet is visually compelling in a demonstration and is bundled even in
threadbare free tiers, which signals real demand. UTM handling is the connective tissue between
link creation and the analytics the category revolves around. Bulk creation, although it
reflects the operational reality that links are often minted at scale, was ultimately cut in a
deliberate act of time-box discipline: the brief is explicit that respecting the three-hour cap
matters more than breadth, and bulk was the feature whose interview value was lowest per unit
of time once its interactions with partial success and idempotency were priced in. It survives
as a specified roadmap item rather than a rushed implementation. Conversely, the features
excluded from the start, such as custom domains, per-user authentication, geo and device
targeting and conversion tracking, were excluded not because they lack value but because each
one carries configuration and infrastructure weight disproportionate to a three-hour box, and
naming them explicitly as roadmap items demonstrates that the omission is a judgement rather
than an oversight.

## 5. Justifying the harder design decisions

Two decisions deserve deeper justification because they are the ones most likely to be probed in
a defence, and because in both cases the obvious choice is not the chosen one.

The first is the choice of SQLite over a heavier database such as Postgres or MongoDB, and over
a containerised deployment orchestrated by Docker Compose or Kubernetes. The reasoning is an
argument about asymmetric risk rather than about database features. The upside of introducing a
real database server and container orchestration in this context is marginal: the architecture
would look slightly more serious on paper. The downside is severe and probabilistic: if the
reviewer's machine trips over a port conflict, a Docker version mismatch, an image that will not
pull, or a permissions issue, the project cannot be run at all, and at that point the quality of
the code inside becomes irrelevant because it is never seen. Trading a small risk of looking
under-engineered for a real risk of being unevaluable is a poor exchange. The brief itself
reinforces this reading, since it offers SQLite as the fully fledged option and in-memory
structures as the minimal one, and does not so much as mention a standalone database server,
which signals that the expectation is judgement about scope rather than heavyweight
infrastructure. MongoDB would be a particularly weak choice because the data is a textbook
relational shape, a table of codes and an append-only table of clicks joined by a foreign key,
so reaching for a document store would invite the question of why and yield no strong answer.
Crucially, none of the benefits of a scalable architecture are actually forfeited, because the
storage layer sits behind a repository interface: the reliability of friction-free evaluation is
kept, while the path to Postgres or Redis is preserved as a drop-in implementation. The
scalability story lives in the abstraction, not in the choice of engine, and stating this
trade-off explicitly in the design notes converts a possible criticism into evidence of
deliberate reasoning.

The second is the choice of random base62 codes with retry over a monotonic counter encoded to
base62. The counter approach is denser and never collides, which makes it superficially
attractive, but it produces sequential, guessable identifiers. Guessable identifiers make the
entire corpus of links enumerable, which is both a privacy exposure, since links are often
semi-private, and an invitation to scraping and abuse. A counter also reintroduces shared
mutable state, which becomes a contention point and a coordination problem the moment the
service runs on more than one node. Random generation sidesteps both problems at the cost of
needing to handle the rare collision, and that cost is discharged cleanly by a uniqueness
constraint in the database plus a retry, which pushes the race resolution down to the storage
layer where it belongs rather than trying to reason about it in application code. The honest
limitation is that random generation does not scale to astronomically high write rates without
care, and the design notes acknowledge that at extreme distributed scale one would move to a
Snowflake-style scheme or pre-allocated per-node ranges, which is the correct place for that
complexity to appear rather than in a three-hour MVP.

## 6. Idempotency and deduplication, kept as separate concerns

An early version of the design made link creation idempotent by keying it on the full normalized
target URL, so that the same URL returned the same code while any query-parameter change minted a
new one. That approach was reconsidered, because on closer inspection it quietly conflates two
genuinely different problems, and conflating them is exactly the sort of thing a careful reviewer
is likely to probe. The first problem is safe retrying: a client issues a create request, the
network drops the response, the client retries, and the service must not end up having created two
links. This is idempotency in its precise, HTTP sense, and it is fundamentally a property about
surviving failure and repetition. The second problem is destination deduplication: the wish to
avoid an accumulation of many different codes all pointing at the identical URL, which fragments
analytics and clutters the namespace. This second concern is a product and data-modelling decision,
not an idempotency concern at all. Keying creation on the URL solves the second problem and, as a
side effect, appears to solve the first, but it inherits every weakness of using a URL as an
identity, and those weaknesses are real.

The most serious of them is that URL-keyed deduplication does not survive multi-tenancy, which
directly undermines the project's own claim to be built for evolution. The instant the service
grows per-user accounts, one user shortening a URL that another user already shortened would
receive the other user's code, and with it their label, their expiry and their click analytics.
That is an ownership and data-leak problem, and the fix is that the deduplication key must become
the pair of owner and URL rather than the URL alone. A second weakness is that URL equivalence is
itself ill-defined: parameter ordering, trailing slashes, host casing, default ports and
percent-encoding all raise the question of when two URLs are "the same," and any answer either
collapses URLs the origin treats as distinct or misses duplicates the user considers identical.
The very existence of that swamp is evidence that a URL is a leaky identity to hang idempotency on.

The revised design therefore separates the two concerns and applies the correct mechanism to each.
Creation produces a new code by default, a choice that stands on its own merits without appeal to
what any particular vendor does: each link remains an independent unit of measurement, so two
campaigns pointing at the same page keep separate statistics; creation acquires no surprising
cross-request coupling; and the behaviour survives the later arrival of multi-tenancy without
change. Safe retrying is handled the textbook way, through an optional
Idempotency-Key header: the first request under a given key is processed and its response cached,
and any repeat under the same key replays that original response instead of creating a duplicate,
while the same key presented with a different body is rejected so that a client bug surfaces rather
than hides. This is not only the industry-standard pattern, popularised by payment APIs where
duplicate writes are unacceptable, it is also strikingly on-theme for a chaos-engineering role,
because idempotency keys exist specifically to make writes safe under the network failures and
retries that chaos engineering deliberately induces. Destination deduplication is preserved as a
genuine product feature but demoted twice over: first to an explicit, off-by-default flag, so that
the multi-tenant ownership concern is confined to a path someone consciously chose; and then out
of the three-hour build entirely, kept as a fully specified design rather than an implementation,
because it was the lowest-value item per unit of time in the box. Its specification records the
one rule that matters most: normalization exists only to compute the deduplication hash, and the
stored, redirected URL is always the verbatim one the user submitted — otherwise a URL fragment
would be silently dropped and the visitor would land somewhere other than where the creator
pointed. The overall effect is that the design now says something more mature than "creation
is idempotent": it says that idempotency and deduplication are different questions, that it knows
which mechanism belongs to which, and that it has chosen defaults which will not have to be
unwound when authentication arrives.

## 7. Privacy as a first-class constraint

A final decision that the commercial benchmark does not foreground, but which matters
disproportionately for a company operating in the European Union, is the treatment of the data
recorded on each click. It is tempting to store the visitor's IP address verbatim because it is
readily available and useful for rough uniqueness estimates, but an IP address is personal data,
and retaining it without need is a compliance liability rather than a feature. The design
therefore stores only a salted, truncated hash of the IP, which preserves enough signal to
approximate unique-visitor counts while deliberately reducing the re-identification surface. It
is worth stating this precisely, because the distinction matters in a UK/EU context: a salted
hash is pseudonymisation, and pseudonymised data remains personal data under the GDPR for as
long as the salt exists. The claim being made is therefore data minimisation and risk
reduction, not exemption — the design collects less than it could and holds it in a weaker
form, which is the defensible posture, rather than pretending the obligation has disappeared.
Country-level geographic enrichment, which would require a GeoIP dependency and would
reintroduce some of that concern, is consciously deferred. Foregrounding this decision is itself
part of the product argument, because in a three-hour exercise very few submissions will have
paused to consider that the analytics they so eagerly record carry a regulatory shadow, and
demonstrating that awareness is a stronger signal of maturity than any additional feature would
have been.

## 8. Sources consulted

The market picture synthesised above draws on independent comparisons and vendor analyses,
including Zapier's and Buffer's URL-shortener roundups, Efficient App's head-to-head reviews of
Dub, Bitly and Short.io, and Bitly's own comparison and Google-shutdown analyses. These were
read against one another so that the taxonomy and the strategic reading reflect points of
agreement across sources rather than the marketing claims of any single provider.
