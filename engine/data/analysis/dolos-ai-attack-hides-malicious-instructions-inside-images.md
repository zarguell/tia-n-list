Dark Reading describes Dolos, a prompt-injection style attack that hides malicious instructions inside images using steganography. The technique is presented as the next obfuscated phase of prompt injection, aimed at derailing AI agents that process image content alongside text.

Hiding instructions in a benign-looking image matters because image inputs are routinely passed to multimodal models and agents without the scrutiny applied to text prompts. The material read here names no affected model, agent product, victim, or CVE, so the concrete exposure path is not yet established.

Watch for the underlying research to identify which agents were tested, whether the hidden instructions survived common image handling, and what detection exists. Until then, treat Dolos as a demonstrated technique looking for its first documented incident.
