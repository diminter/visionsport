# Facebook connection test

VS-002 checks the configured Page token and Page identity using read-only Graph API requests. The intended Page is **Vision Sport** (ID `1482824814918153`). The numeric ID is the validation target because Page names can change.

## Configuration

Set these existing GitHub Actions Secrets in the repository. Use GitHub's Secrets interface for rotation.

| Secret | Purpose |
| --- | --- |
| `FACEBOOK_APP_ID` | Meta app that issued the Page token |
| `FACEBOOK_APP_SECRET` | App credential used with the app ID to authorize token inspection |
| `FACEBOOK_PAGE_ID` | Expected numeric Page ID |
| `FACEBOOK_PAGE_TOKEN` | Page access token under test |

The workflow defaults to Graph API `v27.0`. Set the optional repository Actions variable `FACEBOOK_GRAPH_API_VERSION` to override it.

## Run after review and merge

Open **Actions → Facebook connection test → Run workflow**, select **main**, and start the run. The job skips other refs. The **Summary** tab shows validation results and missing required scopes. A failed check exits with a nonzero status.

A successful run confirms that Meta returned a valid Page token associated with the configured app, applicable expiration timestamps are current, the token lists `pages_manage_posts` and `pages_read_engagement`, and `/me` returned the configured Page ID and a name.

Publishing remains untested. Scope presence and a successful read do not establish that Meta would accept a post or upload. The workflow performs two possible GET requests and keeps `AUTO_PUBLISH_ENABLED=false`.

## Troubleshooting

| Result | Action |
| --- | --- |
| Missing GitHub Secrets | Check that all four names exist and have values accessible to the job. |
| Invalid token, authentication failure, or app mismatch | Verify the token was issued by the configured app. Regenerate the Page token and update the secret. |
| Expired token or data access | Reauthorize the app as needed, obtain a replacement Page token, and update the secret. A zero expiration timestamp means Meta supplied no finite expiry for that field. Meta can still revoke the token. |
| Wrong token type or Page ID mismatch | Obtain a Page access token for Vision Sport and confirm the configured Page ID. |
| Access denied or missing scopes | Verify the app's permission grants and the operator's Page access, then reauthorize and replace the token as needed. |
| Rate limit, timeout, or network error | Wait before retrying. Check Meta status and runner connectivity if the problem persists. |
| Invalid API response | Verify the configured Graph API version and compare the endpoint schema with Meta's documentation. Keep raw responses out of logs. |

## Security

The app credential authorizes Meta's token inspector and the Page token authorizes `/me`. Meta requires the inspected token as `input_token` in the HTTPS query. Keep request URLs, headers, raw responses, and exception traces out of logs and workflow output. The client blocks redirects and environment proxies. The workflow injects secrets only into the connection step. Use mocked transports for all development and PR tests. Publish, upload, and scheduling operations are outside this workflow.

[Meta Graph API token inspection reference](https://developers.facebook.com/docs/graph-api/reference/debug_token/)

## Diagnostic hotfix findings

The failed [manual run](https://github.com/diminter/visionsport/actions/runs/47370475182) reached the validation step and exited through the generic fallback. Its sanitized log did not record the exception type or HTTP status.

The original client passed its timeout as the second positional argument of `OpenerDirector.open`. urllib interprets that argument as request data. With the original call and a fake socket, the real Python HTTPS request path raised `TypeError` when it tried to send the float as a request body. The previous mocks accepted the float as a timeout, so they missed the defect. This reproduces a failure consistent with the production output. The original run cannot independently confirm the exception or establish credential validity.

The client now passes the timeout by keyword. A regression test runs the default urllib adapter against simulated HTTP wire responses without making live calls. Meta documents `GET /debug_token` with the inspected token in the `input_token` parameter and an app credential for authorization. The request format stays the same.

For failed checks, the summary includes the last attempted stage, an error classification, an allowlisted exception type, and a suggested action. HTTP status and Meta error code and subcode appear when available and validated. For `unexpected_error`, start with the listed stage and reproduce it using fixtures rather than enabling HTTP debugging. A new live check can be dispatched manually from main after review and merge.
