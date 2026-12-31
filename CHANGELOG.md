# Changes

## 0.12.0

- Nine more games come with the bot: 7 Days to Die, Colony Survival, Conan Exiles, Core Keeper, Factorio, Project Zomboid, RuneScape: Dragonwilds, Space Engineers and Valheim.
- Game files can fill in a game's own settings file from the form (`files`), and can use a join code instead of a port (`join_code`).
- Games that do not save when Docker stops them can be told to first (`before_stop`).
- `/delete` keeps the world, but no longer the game itself. `/restore` leaves the game in place, so it is not downloaded again.
- The bot picks a game's usual port if you added it and it is free.
- `/setup status` warns about Docker 29.4.2, in which Steam downloads do not work.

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
