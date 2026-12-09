A Backblaze customer found a tracking pixel in Backblaze's service that transmitted user file metadata, reported as file names, to LinkedIn. Ars Technica carried the finding and Backblaze has since removed the pixel.

The event record so far is thin: a single collector pointer to the Ars Technica report with no technical detail on which pages or clients carried the pixel, how long it was present, or how many users were affected. The core fact is the data flow itself, file metadata leaving a backup provider for an ad-tech endpoint, which is why it drew attention.

What to watch is Backblaze's own account of scope and cause: confirmation of removal, whether any other third-party trackers remain in authenticated or client-facing surfaces, and any statement on retention or deletion of the collected metadata. Treat the LinkedIn receipt as the concrete artifact until a fuller write-up lands.
