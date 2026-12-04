# Facebook publisher

VS-003 prepares text and single-image posts for the Vision Sport Facebook Page (`1482824814918153`). Call `FacebookPublisher.execute()` with a typed `PublicationRequest`. The FastAPI service has no publishing route. The manual GitHub workflow has no credentials, and this milestone includes no production registry or approval storage adapter.

## Modes and safety controls

- **Dry run** is the default. It validates the request and returns its approval fingerprint. It performs no Facebook calls and requires no secrets, approval, or registry. The manual **Facebook publisher dry run** workflow runs on `main` and uses a synthetic text request.
- **Live** requires an explicit `PublicationMode.LIVE` request, `AUTO_PUBLISH_ENABLED=true`, and `DRY_RUN=false` in the future service that calls the agent. The flags default to `false` and `true`, respectively. The request must be due, its declared platform and Page must match the target, and Meta's read-only connection check must verify the configured Page token and destination.
- A trusted approval lookup must return a current, unrevoked `ApprovalRecord` for the supplied reference and the exact fingerprint. The fingerprint binds the publication key, content type, UTF-8 message, UTC schedule, and optional image bytes. The agent checks approval again after the network preflight.
- A durable registry must grant an atomic claim and record the attempt before the agent calls Meta. In-memory storage is reserved for tests.

Use the existing Facebook configuration and Graph API version. The live preflight checks token validity and expiration, issuing app, Page type, Page identity, and the `pages_manage_posts`, `pages_read_engagement`, and `pages_show_list` scopes. Verify separately that the Meta operator can perform the Page's `CREATE_CONTENT` task before future activation.

Text requires a nonblank UTF-8 message. Image requests also require a readable PNG or JPEG with valid image data. `PublisherPolicy` accepts a lower byte limit and a custom request timeout. The default limits are 10,000,000 bytes and 20 million pixels, and the default timeout is 10 seconds per request. Supply only trusted local asset paths to the agent. Future schedulers can submit requests when their UTC timestamp is due. VS-003 does not schedule posts in Meta.

## Graph API operations

| Request | Operation | Identifiers |
| --- | --- | --- |
| Text | `POST /{page-id}/feed` with an encoded UTF-8 `message` | `id` is the post ID |
| Image | `POST /{page-id}/photos` with multipart UTF-8 `caption` and binary `source` | `post_id` identifies the post, and `id` identifies the photo |

The transport uses HTTPS and Bearer authentication, blocks redirects, and returns validated IDs instead of raw payloads. Treat the raw client methods as outbound primitives. Application publishing must go through the agent. Keep request bodies, credentials, response bodies, and exception traces out of logs. [Meta Page Feed reference](https://developers.facebook.com/docs/graph-api/reference/page/feed/) · [Meta Page Photos reference](https://developers.facebook.com/docs/graph-api/reference/page/photos/)

## Registry and reconciliation

Use `publication_key()` to generate the stable key from content ID, edition, platform, and destination Page ID. The registry prevents concurrent claims across workers. An existing attempted or unknown key requires reconciliation. An existing published, failed, or claimed key blocks duplicate submission.

1. `claim()` atomically reserves a new or reconciled key with a unique claim ID and the approved fingerprint.
2. `record_attempt()` commits the attempt before the outbound request. `record_outcome()` conditionally saves the result for that same claim.
3. For an explicit rejection such as HTTP 429, the agent records a failed outcome. A timeout, server error, malformed success, photo ID without a post ID, or failure to persist the outcome produces `PUBLISH_UNKNOWN`. There is no automatic write retry.
4. An operator must establish that the worker has stopped before reconciling a stuck attempt. Use Page activity and available IDs as evidence. Record a found post as published, or clear the key for a new claim only after confirming the prior attempt did not publish. If no conclusion is possible, keep the claim blocked. A new edition is a distinct publication and must never be used to bypass reconciliation.

## Future Supabase integration and activation

Implement a Supabase adapter with a unique key constraint, transactional claim and attempt operations, and compare-and-set transitions keyed by claim ID and expected state. Store durable attempt history, post and photo IDs, timestamps, and reconciliation evidence. Restrict approval, claim, write, and reconciliation operations to trusted roles. Retain stale in-flight claims for operator recovery. Test concurrent workers, crash recovery, revoked approvals, and lost responses against the database before enabling writes.

After independent approval, connect the durable registry and a trusted editorial approval store. Run offline validation and the read-only Facebook connection workflow. Confirm Page identity, access, approved content, and reconciliation ownership. Only then change the flags in the authorized publishing service for a separately approved live test. The dry-run GitHub workflow remains offline.
