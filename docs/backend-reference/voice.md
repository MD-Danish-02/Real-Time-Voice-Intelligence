# Voice
Outbound telephony uses `app/voice_pipeline/plivo_stream.py`: authenticated Plivo WSS events enter Pipecat's FastAPI transport and Plivo serializer, then configured STT/LLM frame processors and the custom Piper TTS adapter. Both Piper voice models are preloaded at backend startup. Redis provides nonce replay protection and one active stream claim per call. The older local browser voice-test session remains for local testing only and is not called by outbound call routes.
## Known gaps (need real infrastructure, not testable here)
* Actual Plivo WSS connectivity, paid provider transcription/LLM quality, real-time latency and caller-heard two-way audio still require a separately approved live test and inference decision.
* STT/LLM/TTS latency is not measured yet (the Analytics "AI Performance" tab says so).
* Call recording capture/upload to S3 with signed URLs and retention jobs is not implemented (settings + UI placeholders only).
* Inbound call routing to a tenant (number -> tenant mapping) is not implemented.
