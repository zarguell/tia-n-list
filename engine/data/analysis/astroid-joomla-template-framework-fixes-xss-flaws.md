The Astroid template framework for Joomla fixed three high-severity cross-site scripting flaws: CVE-2026-154645, CVE-2026-154646, and CVE-2026-154648, each rated 8.4. The issues include stored and reflected XSS in the astroid_template_framework Joomla extension, which is widely used to build and style Joomla sites.

XSS in a template framework is broadly impactful because the vulnerable code runs on every page rendered by sites using the framework, allowing injected scripts to execute in visitors' browsers. Stored variants are especially dangerous since a single malicious input can persist and affect all subsequent visitors until the framework is patched.

Administrators running Astroid-based Joomla sites should update to the fixed version immediately and review any content or settings that may have been injected through the vulnerable fields. Watch for public exploit code and for additional advisories if more flaws are found in the same component.
