Turns out many chatbot guardrails only scan the start of your message to save on latency. Anything past that point never gets checked, but the LLM still reads and follows the whole thing. The same trick worked on chatbots from several major companies. A few other bypasses worked too: a friendly "loyal customer" tone, ASCII-encoded requests, and fictional framing.

via reddit r/cybersecurity: A travel company's bot refused to write Python, then wrote it when the same request sat at the end of a long trip-planning message
