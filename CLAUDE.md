# Bozo Bet — notes for Claude

Read `README.md` first. Deploys from `main` through `infra/pipeline.yaml`.

## Bugs & ideas (App Hub feedback)
When asked "any bugs to fix?", "what's on the list?" or similar: read this app's open items from DynamoDB
`apphub-feedback` in this app's own AWS account (us-east-1). Items: `pk` = `bozobet`, `sk` = id (`FB-XXXXXX`), `text`,
`status` (open | done | wontfix), `source`, `context` (Slack thread messages, page), `files` (keys in
`s3://apphub-feedback-<account>/bozobet/<id>/`). They come from the web footer's "Report a problem or idea" (signed-in viewers and players) and App Hub. Use your AWS profile for this app's account (this repo is public: no account ids here). Bugs and ideas aren't split: decide when fixing.
- List open: `aws dynamodb query --table-name apphub-feedback --key-condition-expression "pk = :a" --filter-expression "#s = :o" --expression-attribute-names '{"#s":"status"}' --expression-attribute-values '{":a":{"S":"bozobet"},":o":{"S":"open"}}' --profile "$AWS_PROFILE"`
- Files: `aws s3 cp s3://apphub-feedback-<account>/bozobet/<id>/ . --recursive --profile "$AWS_PROFILE"`
- After the fix is pushed: `aws dynamodb update-item --table-name apphub-feedback --key '{"pk":{"S":"bozobet"},"sk":{"S":"FB-XXXXXX"}}' --update-expression "SET #s = :d, note = :n, updated_at = :t" --expression-attribute-names '{"#s":"status"}' --expression-attribute-values '{":d":{"S":"done"},":n":{"S":"<commit sha>: <what changed>"},":t":{"S":"<ISO time>"}}' --profile "$AWS_PROFILE"`
  (`wontfix` + a note for ones you decide against). Everyone's list, across apps: https://hub.claytondavis.dev/feedback
