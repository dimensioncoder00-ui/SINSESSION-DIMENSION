# Sin Session Bot — User Guide

Sin Session Bot is a private Telegram session-management workspace. Every locally added session is stored inside the Telegram user's own bot directory and is kept separate from other users.

## Access and subscription

- Only approved users can use the bot.
- Open **Subscription** from the home menu to see your access status, expiry date, user ID, and channel-membership status.

## Adding sessions

Open **Add session** and choose one of the supported methods:

- **Phone + code:** Sign in using an international phone number and the Telegram login code. If the account has two-step verification, Telegram will also request its current password.
- **QR login:** Scan the generated QR from Telegram → Settings → Devices → Link Desktop Device.
- **Telethon file or StringSession:** Import an existing authorized Telethon session.
- **Pyrogram file or session string:** Import and convert a supported Pyrogram authorization.
- **Bot token:** Create a bot-account session using a BotFather token.
- **Direct file drop:** Send a `.session` file directly to the bot.
- **ZIP import:** Send a ZIP containing multiple `.session` files. Invalid entries are skipped and reported.

Saved filenames include the phone number and Telegram ID whenever the account exposes a phone number.

### Clone Session (existing user account)

Open **My sessions → a user session → Clone Session → Clone & create new**. The bot uses the existing authorized account to approve a *new* Telegram login token; it does not copy the old SQLite file or reuse its authorization key. This normally avoids re-entering the phone number or OTP. If Telegram demands two-step verification for the new login, send the account's **current** 2FA password in the bot's private chat, then manually delete that message. No password is retained as part of the clone.

After Telegram confirms the new authorization, the bot immediately sends a fresh `.session` document **in your private bot chat**. The old authorization stays active. Choose:

- **Add to bot:** Save the new authorization alongside the old one. Both remain independently usable; account automation (especially Auto Logout) is not applied to cloned sessions.
- **Logout old session:** Add the new file to the bot if needed, verify it is still authorized, then invalidate and remove **only the old** authorization. If saving or verification fails, the old session is left intact.
- **Keep file only:** Leave the new authorization active and available from your delivered document, without storing it in the bot. Delete the message manually if you no longer want the file in Telegram chat history.

Bot-token sessions cannot be cloned with this flow. If you cancel while Telegram is waiting for 2FA, the bot looks up and terminates only the newly approved test authorization; if it cannot identify or verify removal, it warns you to inspect Telegram Devices. Telegram may reject or rate-limit device approval; in that case the old authorization is never logged out. Do not forward the exported file—it grants account access.

## My Sessions

The session list displays ten entries per page. Every entry shows the account name and phone number. Calling-code filters such as `+91`, `+1`, or `+44` can narrow the inventory by region.

### Bulk health scan

Use **Bulk health scan** to check every session in your inventory. The report includes:

- Active or expired authorization state
- Two-step-verification state
- Authorized-device count
- A concise issue summary

### Account information

**Account Info** displays the live Telegram identity, phone number, username, data center, Premium state, 2FA state, and chat/group/channel ownership counts.

### Edit account details

For user sessions, the profile editor supports Telegram-authorized changes to:

- First and last name
- Public username
- Bio
- Date of birth
- Profile photo upload, replacement, or removal

Telegram may reject unavailable usernames, invalid names, unsupported images, or changes blocked by its own rate limits.

### Account age and limits

- **Account Age** requests the available account-age information from the configured Telegram service.
- **Check limits** requests the account's current restriction information from `@SpamBot`.

### Get Login OTP

This section reads the latest applicable message from Telegram's official service account `777000`, extracts the most recent login code when present, and shows the original message with its IST timestamp.

## Chats

Chats can be filtered by users, bots, groups, channels, administrator roles, and ownership. Chat lists use different icons for each peer type.

Inside a conversation you can:

- Read the latest ten messages from oldest to newest
- Send a new message
- Reply to a selected message
- Edit or delete eligible outgoing messages
- Mark the conversation as read
- Pin an eligible message
- Leave groups and channels

**Start chat** accepts a public `@username` or a Telegram-resolvable user ID. A numeric ID must already be known to that Telegram account because Telegram normally also requires an access hash.

Group and channel tools can create a new group/channel or join one using a public username or invite link.

## Two-step verification

**Manage 2FA** shows whether Telegram two-step verification is enabled, its hint, and recovery-email status.

- Accounts without 2FA can set a password and optional hint.
- Changing or removing existing 2FA requires the current password because Telegram enforces that verification.

## Authorized devices

The Devices section displays current and other Telegram authorizations. You can terminate an individual non-current device or log out every other device while keeping the stored session active.

## Automation

Automation settings are private to each bot user and are disabled until enabled by that user.

### Auto-2FA

When enabled, a configured password and optional hint are applied after adding a new local user session—but only when that Telegram account does not already have 2FA.

### Auto Logout

When enabled, every other Telegram authorization is terminated immediately after a new local session is added. The newly stored session remains active.

### New-device alerts

Device alerts are disabled by default. When enabled, the bot first records existing authorizations as a baseline. Later devices generate an alert containing the account, device model, platform, app version, IP address, location, creation time, last-active time, and quick termination controls.

### Dimensionwork naming

The Dimensionwork toggle only changes local session display names. When enabled, saved sessions are named `dimensionwork`, including sessions added while the toggle is on. Disabling it restores the prior display names. It does not message accounts or join chats.

### Owner-only Dimensionwork action

The owner can open the **Dimensionwork** action after adding a user session or from that session's details. It requires a separate confirmation and runs only for that selected session: join `@id_seller_official` and the configured invite group, DM `@bmw_huuu` with `hy sir Hello`, set the Telegram profile first name and local display name to `dimensionwork`, send `/start` to `@Id_seller_dimension_robot`, then clear only that bot's private chat history for this session. It does not leave the channel/group or block the bot; future bot messages can still arrive. Bot-token sessions and non-owner users do not get this action.

### Owner-only Clear Chats

From a user session's details, the owner can preview and confirm **Clear chats** for that one session. It blocks other bot accounts, leaves other groups/channels, and clears other private chat histories with Telegram's both-side revoke option where supported. Saved Messages are included. The Dimensionwork bot, channel, group, and DM are preserved. Telegram does not let the bot erase every other member's group/channel messages; those chats are left instead. The action does not log the selected session out.

## Exporting and deleting

- **Export** sends one `.session` file.
- **Export multiple** creates a named ZIP containing selected session files.
- **Remove without logout** deletes only the bot's local file and database record.
- **Bulk remove** lets you select and confirm multiple local sessions for removal. It deletes their local files and database entries, but does not log the Telegram accounts out.
- **Logout session** invalidates the Telegram authorization and then removes the local session.

Session files grant account access. Store exports securely and never send them to untrusted people.

## Message and file behavior

Your input messages and uploaded session files remain visible in your private bot chat. The bot does not automatically delete them. Delete sensitive chat messages manually when you no longer need them.

## Time display

Displayed dates and times use India Standard Time in 12-hour format.

## Support

