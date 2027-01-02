# Changes

## 0.19.0

- RuneScape: Dragonwilds tells the public list the IP address of your tunnel instead of your home IP.
- Conan Exiles should now stay out of the public list: the bot blocks the service that it tells its name. Admins can turn it on under `/settings`.
- For these two the bot shows the IP address of your tunnel when the server is up. Conan Exiles does not take names.
- Servers you already have follow at their next `/start` or `/restart`.
- Templates: `{{PUBLIC_IP}}` in `env` and `how_to_join`, and `list_hosts` for what a game only contacts for its public list.

## 0.18.0

- Hide your home IP from public server lists with a VPN: `vpn` in `config.yml`. It is for Conan Exiles, Space Engineers, Dragonwilds and Colony Survival, and for 7 Days to Die when it is listed. Without the VPN these then do not start. Off unless you set it.
- `/setup status` tests whether that VPN really shows another IP.
- Templates: `listed` says that a game tells a public list about itself.

## 0.17.0

- 7 Days to Die: **Show in the public server list** under `/settings`, off by default. Only admins of the bot see it, because the list shows the machine's home IP.
- Templates: `admin_only: true` hides an option from everyone but the admins.
- README: the playit container needs the network type **Host**.

## 0.16.0

- 7 Days to Die: a field for the server's name in the game, and the bot says how to join. The game's search does not show servers behind a tunnel.
- Become admin with a field on the form in 7 Days to Die, Vintage Story and Colony Survival. The other games with admins already had one.
- `/settings` can have three pages. For 7 Days to Die, the sandbox code and crossplay are under **More settings** now.
- `/setup ports` refuses a port that is in two lines.

## 0.15.0

- The public port of a tunnel can differ from the port on your machine. Write it in the address, such as `12010-12012 play1.example.com:29928`, and the bot sets up each game for it. Servers you already have follow at their next `/start` or `/restart`.
- `/setup ports` says so when an address has no public port.

## 0.14.0

- Every built-in game takes mods now. New are Core Keeper (Steam Workshop links), Colony Survival and RuneScape: Dragonwilds (`/mod-upload`).
- Mods that a Steam Workshop mod needs are added for Core Keeper, Conan Exiles and Project Zomboid.

## 0.13.0

- Mods by link: Steam Workshop for Conan Exiles, Project Zomboid and Space Engineers, Thunderstore for Valheim. The mods that a Valheim mod needs come along, and the bot looks up the mod names for Project Zomboid.
- `/mod-upload` unpacks `.zip` files for 7 Days to Die and Valheim. Uploading a `.dll` for Valheim works now; it was refused before.
- `/settings` has a second page, **More settings**.
- 7 Days to Die: a sandbox code instead of a difficulty. The game no longer has that setting, so the menu in 0.12.0 did nothing.
- Games run on the ports of their address, so one row of ports such as `10001-10003` works for all of them.
- When a game does not start because of an old mod, or because Epic refuses it, the bot says so and stops it.
- Vintage Story: game mode, creatures, storms, PvP and seed.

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
