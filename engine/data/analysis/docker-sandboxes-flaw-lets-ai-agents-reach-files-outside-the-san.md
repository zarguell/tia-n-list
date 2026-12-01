Docker fixed a high-severity flaw in Docker Sandboxes, found by En, that let AI agents reach files outside their sandbox. The issue undermines the isolation guarantees that sandboxes are meant to provide for agentic workloads.

Organizations running AI agents under Docker Sandboxes should update to the patched release and review whether agents accessed paths beyond their intended scope.

Watch for a CVE assignment and further technical details on the escape mechanism.
