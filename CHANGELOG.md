# Changelog

What each version added and what was measured. Newest first.

## v0.1 Streaming proxy

- OpenAI-compatible `POST /v1/chat/completions`, normal and streaming.
- Startup fails on invalid config or a weak admin token.
- Mock provider with adjustable latency, errors, token counts and scripted replies.
- Upstream failures before the first chunk return a real error status. Later ones are reported inside the stream.
- Unsupported fields such as `tools` return a 400 that names the field.

Checked: 18 tests, and the OpenAI SDK against a local Llama 3.2 model through Ollama in both modes.
