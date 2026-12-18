# Assignment and resolution behaviour

## 1. Fresh email vs reply
- Gmail `message.id` identifies an individual message.
- Gmail `threadId` identifies the conversation.
- A new thread creates one ticket.
- A later message with the same thread ID is attached to the existing ticket; it does not create another ticket.
- The message ID uniqueness constraint prevents duplicate ingestion.

## 2. Rule-first classification
The rules in `config/categories.json` are evaluated before any AI classifier. The best keyword match wins; unmatched messages go to Other / Unclassified. AI fallback is off by default. Add an approved AI classifier only after defining confidence thresholds, privacy rules and provider credentials.

## 3. Default resolution policy
| Category | Default resolution | Behaviour |
|---|---|---|
| New Releases / Enhancements | Reply-based auto | Only an explicit configured success phrase in a reply closes it |
| Summary / Revoke | Reply-based auto | Only an explicit configured completion phrase in a reply closes it |
| Tariff Updates | Manual | Employee/admin uses Resolved action |
| Redmine | Manual | Employee/admin uses Resolved action |
| User Validation | Manual | Employee/admin uses Resolved action |
| Patient Portal | Manual | Employee/admin uses Resolved action |
| Open Issues | Manual | Employee/admin uses Resolved action |
| New ID Assignment | Manual | Employee/admin uses Resolved action |
| Bad Mapping | Manual | Employee/admin uses Resolved action |
| Support Calls | Manual | Employee/admin uses Resolved action |
| Other / Unclassified | Manual | Employee/admin uses Resolved action |

Edit the category JSON to change which categories use `reply_auto` and the phrases accepted. Avoid generic phrases like "thanks", "noted", "will check", "working on it", "please confirm" or "we are looking into it".

## 4. Round robin
- Separate round-robin cursor for each category.
- Only active employees eligible for that category are included.
- If no employee roster is configured, ticket remains unassigned.
- Admin may override the assignee. Every assignment is recorded in the audit log.

## 5. Transfer requests
- Employee submits a reason and optional target employee.
- Admin approves or rejects.
- Approval updates assignee and writes an audit record.
- Employee cannot directly transfer a ticket.

## 6. Manual resolution
Manual categories remain open even when replies arrive. The employee/admin must explicitly select Resolved. The UI/API records actor, previous state, new state, reason and timestamp.

## 7. Production safeguards to add before rollout
- Verify AHUD JWT and enforce role/ownership rules on every API route.
- Add employee-specific ticket visibility filters.
- Add attachment metadata and secure attachment storage if required.
- Add automated tests using a Gmail test mailbox.
- Confirm category keywords and reply success phrases with ticket owners.
- Consider Gmail Pub/Sub push notifications and retry monitoring.
