# Cross-computer installation

1. Extract this ZIP file.
2. Copy the enclosed `fjd-reply-monitor-feishu` folder into:
   `C:\Users\<username>\.codex\skills\`
3. The final skill file must be:
   `C:\Users\<username>\.codex\skills\fjd-reply-monitor-feishu\SKILL.md`
4. Start a new Codex task (or restart Codex).
5. From the skill folder, run:
   `node scripts\self_test_shared_rules.js`

This package contains no real campaign IDs, customer or sender email addresses, Feishu chat IDs, or credentials. Each campaign must configure its own allowlist, sender mailboxes, sales chat, review chat, and manual-verification chat.