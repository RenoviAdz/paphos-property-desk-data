# Paphos Property Desk public data · Demo

Early research demo, not a complete Paphos inventory or property valuation. The feed contains real observations from selected public sources. Per-listing price history begins when tracking starts; no previous prices or sales are invented.

`public/state.json` contains public-source data only. Private manual entries, local paths and write tokens are excluded. The public website is read-only. Source URLs and check status accompany the records. Project starting prices are separate from individual unit prices. Developer construction-stage claims are not independently verified approvals or delivery dates.

The GitHub Actions workflow checks reviewed sources daily around **08:17 Asia/Nicosia** (best effort). Two UTC trigger slots accommodate daylight saving, with a daily guard. GitHub may delay runs or disable scheduled workflows on inactive public repositories after 60 days; check Actions periodically. Failed fetches preserve the last good observations and never imply a sale. This repository does not collect from Bazaraki.

Sources: Central Bank of Cyprus quarterly valuation indices; CYSTAT monthly permitted dwelling units; DLS publication links; selected public Pafilia and Domenica Group pages. Leptos project announcements are reference links only. It is not a transaction-price feed.

The collectors respect robots policies, reviewed HTTPS hostnames, small response limits and low request frequency. Public-page parsers fail closed on unexpected fields. No authentication bypass, private APIs, seller contacts, photographs or copied marketing descriptions are used.

Data and source publications remain attributable to their original publishers. Natural Earth mapping, where shown by the website, is public domain.
