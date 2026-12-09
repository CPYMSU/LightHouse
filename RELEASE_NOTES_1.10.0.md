# LightHouse OS 1.10.0

- Approve an entire Basic conversation to let the agent edit workspace files and run terminal commands across later turns. The permission screen explains the scope before approval, and `/auto off` revokes it. A new conversation starts with its own approval.
- LightHouse defines the approval policy in its own source for both the native and OpenCode engines. Terminal commands run with the selected user's operating-system permissions.
- Fixed the Windows installer permissions on the verified OpenCode executable so the ordinary scheduled service can start it. The installer also repairs access on an existing verified managed executable.
- Startup failures report the failing stage and Windows error code when available.

Run the standard Windows installer to update. PowerShell 5.1 and model settings continue to use the same installation flow.
