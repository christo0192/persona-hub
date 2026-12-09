"""Lead chat: one question about one lead, answered by the model from that lead's record.

The browser queues a question through the API; the `chat` loop claims it, masks it, asks the
database for the context (built there, from the request's lead only), renders a delimited prompt,
runs the model under the shared weekly limit floor, checks the answer and stores it. Modules:
`settings` (HUB_CHAT_*), `context` (rendering, refs, budget), `prompt` (the private template),
`validate` (the answer checks), `store` (the worker's SQL functions), `status` (the published
state), `runner` (the loop body).
"""
