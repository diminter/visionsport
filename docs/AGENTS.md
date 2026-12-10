# Planned runtime agent contracts

Each agent is planned to accept a typed request and return a typed result. Requests carry a run ID and stable input IDs. Results include output IDs, source references where applicable, and actionable error details on failure. The orchestrator owns retries and uses persisted step state to resume work. Interfaces below describe future work.

| Agent | Responsibility | Input → output |
| --- | --- | --- |
| Master Orchestrator | Coordinate scheduled jobs, dependencies, and retries | Job request → run summary and step statuses |
| Football Data Agent | Normalize football fixtures, live scores, and results | League IDs and time window → football match records |
| Basketball Data Agent | Normalize basketball fixtures, live scores, and results | League IDs and time window → basketball game records |
| Sports News Scout | Discover eligible news and preserve attribution | Topics, time window, and source allowlist → attributed story leads |
| Sports Analytics Agent | Calculate metrics with documented methods | Normalized records and metric definitions → metric values and provenance |
| Content Strategy Agent | Prioritize stories and choose formats | Leads, analytics, and editorial calendar → assignments |
| AI Sports Journalist | Draft grounded articles | Assignment and source records → article draft with claim references |
| Comic Story Agent | Write a panel-by-panel sports narrative | Assignment and verified facts → storyboard with dialogue |
| AI Art Director | Specify visual direction and brand constraints | Storyboard or article brief and brand rules → art brief |
| Image Generator Agent | Produce images from approved briefs | Art brief and generation options → stored image IDs and generation metadata |
| Banner Designer Agent | Compose channel-ready variants | Image IDs, approved copy, and template → banner asset IDs |
| Fact Checker Agent | Verify claims against evidence and flag conflicts | Draft and source records → claim verdicts and review status |
| Social Media Publisher | Send approved content and record outcomes | Approved queue item, target, and idempotency key → delivery outcome and platform post ID on success |
| Marketing Analytics Agent | Summarize performance across published content | Post IDs and reporting window → performance report |
| System Guardian | Detect failed runs, stale data, and budget overruns | Run history, checks, and thresholds → incidents and alerts |

The publisher must require both explicit publishing enablement and recorded human approval. A disabled run returns a skipped outcome before any platform call. Scheduled agents and live integrations are reserved for later milestones.

## Facebook publisher foundation

VS-003 implements the Facebook portion of the Social Media Publisher contract. The agent accepts a text or image publication request and returns a dry-run, blocked, duplicate, published, failed, or unknown result. Live mode requires durable claim and attempt persistence, exact-content approval, and verified Page access. Unknown outcomes require operator reconciliation before the key can be claimed again.

## Persistent publication state

Use the Supabase registry for durable claims and outcomes when production publishing is separately activated. Approval lookup is read-only to the publisher. Keep trusted database credentials out of ordinary content agents and record reconciliation evidence through the operator process. See the [Supabase integration guide](SUPABASE_INTEGRATION.md).

## Controlled launch publication

The preparation agent persists immutable drafts and never creates approvals. Editorial operators approve exact fingerprints. The live runner uses the transactionally authorized dispatch path for managed editions and reuses the publisher for Meta preflight and outcome handling. See the [first publication runbook](FIRST_LIVE_PUBLICATION.md).

## Marketing content preparation

Pass local upload bytes or a template through the media-source contract. Content preparation validates and previews the final file and can persist it privately. Editorial approval remains a separate operator action. See the [Custom Media Upload guide](CUSTOM_MEDIA_UPLOAD.md).

## Administration dashboard

Use the Hub to prepare and request review of editions. Agent statuses are read-only and use actual stored runs. Publish only through the controlled workflow.
