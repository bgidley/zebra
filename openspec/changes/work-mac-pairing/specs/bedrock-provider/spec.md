## ADDED Requirements

### Requirement: Cross-provider model pins
A model pinned by a workflow synced from another Zebra SHALL run at its tier when the local provider
cannot serve it: an OpenRouter slug on Bedrock, a Bedrock model ID or ARN on OpenRouter.

#### Scenario: OpenRouter slug on Bedrock
- **WHEN** a task pins `anthropic/claude-sonnet-4.5` and the provider is Bedrock
- **THEN** the provider is built for the `medium` tier

#### Scenario: Bedrock ARN on OpenRouter
- **WHEN** a task pins a Bedrock inference-profile ARN and the provider is OpenRouter
- **THEN** the provider is built for the tier the ARN names, not for the ARN as a slug
