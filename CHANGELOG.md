# Changes

## 0.11.0

- Games with several ports. An address can have a row of ports such as `7777-7779`, or a list such as `7777,7780,27015`.
- Unraid app templates (`.xml`) work as games when you put them in the `templates` folder.

## 0.10.0

- Every game is a file of its own. Put yours in the `templates` folder next to `config.yml`. A mistake in one file does not affect the other games, and `/setup status` shows it.
- Games can leave out `port_pool`. They then use every port you set up.
- The Unraid template has a setting for the backups folder.

## 0.9.0

- `/setup` in Discord replaces copying IDs and editing files. Only the owner of the bot can use it.
- `/backup` and `/restore`, plus an automatic backup of each server once a day. The newest 3 are kept.
- A server counts as up only when the game says that it finished loading.
- A licence file, and a version number in the log and in `/setup status`.
