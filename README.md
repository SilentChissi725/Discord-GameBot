<img src="unraid/icon.png" alt="" width="96">

# Discord GameBot

A Discord bot that lets friends create, start and stop game servers on your Unraid machine. One container, no open ports, no web page.

> The code is public so that you can check what it does. It is not free to use: each machine needs a purchased licence. See [LICENSE](LICENSE).

| Command | What it does |
| --- | --- |
| `/create` | Makes a new server. A form asks for the version, mods and so on |
| `/settings` | Opens that form again for a server you made |
| `/servers` | Lists the servers, their state and address |
| `/start` `/stop` `/restart` | Power, for any listed server |
| `/mods` | Shows the mod files on a server |
| `/mod-upload` `/mod-remove` | Adds or removes mod files |
| `/backup` `/restore` | Saves a copy of a server you made, or brings one back |
| `/delete` | Removes a server you made. The world is kept |
| `/setup` | Sets up the bot. Only for its owner |

## Setup

### 1. Discord

1. At <https://discord.com/developers/applications> choose **New Application**, and copy the **Application ID**.
2. Under **Installation**, untick **User Install**. Under **Default Install Settings > Guild Install**, add the scope `bot` and the permissions **View Channels**, **Send Messages** and **Send Messages in Threads**. The bot needs nothing else, and none of the **Privileged Gateway Intents**.
3. Under **Bot**, choose **Reset Token** and copy the token. Keep it secret.
4. Open this link with your Application ID filled in, and add the bot to your Discord server:
   `https://discord.com/oauth2/authorize?client_id=APPLICATION_ID`

It does not matter if other people can add your bot. It only listens to the Discord server that you choose with `/setup`, and only you can use that command. If you still want to be the only one, set **Install Link** to **None**, turn **Public Bot** off under **Bot**, and add `&scope=bot+applications.commands&permissions=274877910016` to the link.

### 2. Unraid

1. Open the Unraid terminal and paste:

   ```
   wget -O /boot/config/plugins/dockerMan/templates-user/my-GameBot-Manager.xml https://raw.githubusercontent.com/SilentChissi725/Discord-GameBot/main/unraid/gamebot.xml
   ```

2. Go to **Docker > Add Container** and pick **GameBot-Manager** under **Template**.
3. Paste the bot token and click **Apply**.

### 3. In Discord

Log in as the account that made the bot, and run:

1. `/setup general` to choose who can use the bot, the limits, and whether you accept the Minecraft EULA.
2. `/setup ports` to enter the ports for new servers, each with the address that friends type to join. In playit, or whatever tunnel you use, point each address at that port on your machine. Use TCP and UDP.
3. `/setup existing` to let friends start and stop containers you already have. Skip it if there are none.
4. `/setup status` to check that nothing is missing.

What you choose there wins over the container settings and `config.yml`. `config.yml` is still there for things like mod uploads and how often backups are made.

## Games and mods

These games come with the bot and are updated with it: Minecraft (Paper or Vanilla), Minecraft with mods, CurseForge modpacks, Modrinth modpacks, Vintage Story with mods, and the nine [below](#more-games).

### Minecraft

- **Version and Java:** pick a Minecraft version and the bot picks the Java that fits. For modpacks, choose the version range that the pack's page shows.
- **Mods:** paste links from modrinth.com or curseforge.com. Mods that a Modrinth mod depends on come along. For CurseForge mods, add those links yourself.
- **CurseForge key:** put it in the container settings under **CurseForge API key**. If you installed the bot before that field existed, add a variable with the key `CF_API_KEY`.
- **Mods that CurseForge does not let programs download:** the bot posts the list with links. Download them in a browser, add them with `/mod-upload`, then `/restart`.
- **Other settings:** `server.properties` is in the server's folder. Stop the server, edit it, start it. Values that are in the form or in the template are written again at every start, so change those there.

### Vintage Story

- **Mods:** enter mod IDs from mods.vintagestory.at. Mods they depend on come along. Your own mods go in with `/mod-upload`.
- **Admin rights:** open the terminal on Unraid, type `docker attach GameBot-NAME`, then `/op PlayerName`. Leave with Ctrl+P, Ctrl+Q. Ctrl+C would stop the server.
- **Other settings:** `serverconfig.json` is in the server's folder.

### More games

These come with the bot too. Each needs an address in `/setup ports` with at least this many ports. [Addresses](#addresses) explains the easiest way.

| Game | Ports | Memory limit | Disk | Mods | Good to know |
|---|---|---|---|---|---|
| 7 Days to Die | 3, TCP and UDP | 12 GB | 17 GB | `/mod-upload` | Join with **Connect to IP**. Admins can show it in the public server list under `/settings`, but the list gives everyone your home IP, and joining from it may not work behind a tunnel. For difficulty, loot and blood moons, paste a **sandbox code** from the game: New Game, Sandbox Options. For players on Steam; crossplay can be turned on in the form |
| Colony Survival | 1, TCP | 6 GB | 1 GB | `/mod-upload` | In the public list |
| Conan Exiles | 3, UDP | 16 GB | 5 GB | Workshop links | Uses 8 GB even when nobody plays. Mods have to be up to date, or the server does not start |
| Core Keeper | none | 6 GB | 1 GB | Workshop links | Friends join with the code that the bot shows. Works for players on Steam |
| Factorio | 1, UDP | 4 GB | 1 GB | `/mod-upload` | |
| Project Zomboid | 2, UDP | 11 GB | 8 GB | Workshop links | The bot looks up the names of the mods. You can correct them under **More settings** |
| RuneScape: Dragonwilds | 2, UDP | 8 GB | 9 GB | `/mod-upload` | In the public list. The form asks for your Player ID, from the game's settings |
| Space Engineers | 1, UDP | 12 GB | 15 GB | Workshop links | In the public list. The first start takes 10 to 60 minutes. The CPU needs AVX2 |
| Valheim | 2, UDP | 6 GB | 7 GB | Thunderstore links, `/mod-upload` | Mods that a mod needs come along |

- `/settings` has more pages, such as **More settings**, with things like loot and the size of the world.
- **Admins:** fill in your SteamID or name on the form. Conan Exiles, Project Zomboid and Dragonwilds use an admin password instead. In Core Keeper, the first player to join becomes admin.
- Players need most mods as well. The mod's page says so.
- Mods that a Workshop mod needs are added to the list for you.
- **Colony Survival:** Steam only gives these mods to people who own the game. Subscribe to the mod on your PC, zip its folder (`steamapps/workshop/content/366090/<number>`) and upload it. The bot switches it on.
- **Dragonwilds:** only mods made of `.pak`, `.ucas` and `.utoc` files work. Mods that need UE4SS do not, because the server runs on Linux.
- To update mods, open `/settings` and save, or use `/restart` for Workshop mods.
- **Public lists:** some games tell a public list about themselves. A tunnel only carries players to your server, and the server reports to that list over your own connection, so the list can show your home IP.
  - **RuneScape: Dragonwilds** is always listed. The bot gives it the IP address of your tunnel, so the list shows that one.
  - **Conan Exiles** should stay hidden, because the bot blocks the one service that it tells its name. Admins can turn the list on under `/settings`. It then shows your home IP.
  - **Space Engineers** is always listed, with your home IP.
  - **Colony Survival** is always listed. It goes through Steam's relay, which may hide your home IP.
  - Friends join with the address from the bot. Conan Exiles and Dragonwilds need the numbers of the IP address, which the bot shows when the server is up.
- **To hide your home IP from those lists, use a VPN.** You need a provider that gives you a WireGuard file.
  1. In Unraid, open **Settings > VPN Manager > Import Config** and choose that file. Keep the type **VPN tunneled access for Docker**, press **Apply** and set the tunnel to **Active**.
  2. Put `vpn: {network: wg0, dns: 8.8.8.8}` in `config.yml`, with the name of that tunnel and the DNS server from the file.
  3. Run `/setup status`. It warns you if the VPN shows the same IP as your machine.
  4. Use `/restart` on servers that were already running.

  Only games in a public list use the VPN, and they do not start without it. Friends still join through playit. For that, playit has to be on the network type **Host** with the IP address of your machine as the local address, not `127.0.0.1`.
- Disk space is per server, because each has its own copy of the game. `/delete` keeps the world and removes the game.

### Addresses

`/setup ports` is the list of places where servers can run. Rows of three ports are enough for every game here, so this is all you need:

```
12010-12012 play1.example.com:29928
12013-12015 play2.example.com:31200
```

A server keeps its address until it is deleted. Several servers can share one, and then one of them runs at a time. With two addresses, two games can be up at once.

In front are the ports on your machine. Behind them is the address exactly as friends type it, with the public port.

**With playit.gg:** make one tunnel per address, of the type TCP+UDP, with port count 3. Choose the local port yourself, such as 12010. playit chooses the public port, such as 29928, and shows it on the tunnel's page. Three ports then link up in order: 29928 to 12010, 29929 to 12011 and 29930 to 12012.

In Unraid, set **Network Type** of the playit container to **Host**, and use the IP address of your machine as the local address of the tunnels. With **Bridge**, Minecraft works but most other games cannot be joined, because on Docker 27 and older their answers get lost.

Inside their container, games run on the public port, so that they also tell players the right one. Without a port in the address they use the ports in front. If an address is a list with gaps and the game needs a row, it uses its own ports instead.

When you change an address, `/restart` or `/start` moves its servers to the new public port.

### Uploads

`mod_uploads` in `config.yml` decides who may upload: `admins` (the default), `owners` or `nobody`. A mod is a program that runs on your machine and can reach your home network, so choose `owners` only if you trust everyone with the role.

For 7 Days to Die and Valheim, upload the `.zip` as you downloaded it. The bot unpacks it.

Discord limits the size of uploads. Put bigger files straight into the server's `mods`, `plugins` or `Mods` folder.

### Your own games

Every game is one file in the `templates` folder, next to `config.yml`:

```
gamebot/
  config.yml
  templates/
    my-game.yml          your games
    another-game.yml
    minecraft.yml        your changes to a built-in game
    built-in/            the games that come with the bot, to look at and to copy
```

**To add one:**

1. Copy `built-in/_example.yml` to `templates` and name it after the game.
2. Fill it in from the game's page in Unraid's **Apps**. The file explains every line.
3. Run `/setup status`. If something is wrong, it says which file and why.

Changes are picked up right away. A mistake in one file does not affect the other games. The smallest file that works looks like this:

```yaml
label: My Game
image: someone/my-game     # "Repository" in Unraid
data: /data                # "Container Path" of the folder with the world
port: 7777                 # "Container Port"
protocols: [udp]
memory: 6g
env:                       # "Variables" that are always the same
  PUID: 99
options:                   # variables that friends fill in: 5, and 10 more with "more: true"
  SERVER_NAME:
    label: Server name
    required: true
```

**To change a built-in game,** make a file with the same name that holds only what differs. The rest is still updated with the bot. For example `templates/minecraft.yml`:

```yaml
memory: 9g
env: {MEMORY: 8G, MAX_PLAYERS: 10}
```

To hide it, write `enabled: false`. If the file contains an `image`, it replaces the built-in game completely.

Changes count for new servers. For an existing one, open `/settings` and submit the form. Keep a game's file for as long as it has servers.

A game that keeps its settings in a file of its own, or that is joined with a code, works too. So does one with a list of Workshop mods. See `files`, `join_code` and `links` in the example file.

### Straight from Unraid's Apps

You can also use the template of an app as it is:

1. Install the game once in Unraid. You can remove the container again afterwards.
2. Copy its template to the `templates` folder, for example:

   ```
   cp /boot/config/plugins/dockerMan/templates-user/my-Valheim.xml /mnt/user/appdata/gamebot/templates/
   ```

3. Run `/setup status`.

The image, ports, folders and variables are taken over. Server names and passwords become questions on the form. Web pages, RCON and other admin ports are left out, so that they do not end up on the internet.

**Look at the password variables**, because app templates often come with a standard admin password that everybody knows. Change it in Unraid before you copy the template, or in a file next to it. That file has the same name without `my-`, and holds only what differs. For example `templates/Valheim.yml`:

```yaml
memory: 6g
env: {ADMIN_PASSWORD: something-long}
options:
  WORLD_NAME: {label: World name, default: MyWorld}
```

Apps that need full access to the machine or start commands are refused.

### Games with several ports

Write `ports` instead of `port` in the game's file, with the main port first:

```yaml
ports: 7777-7779               # a row
ports: [7777, 7780, 27015]     # or a list
ports: [7777/udp, 27015/tcp]   # each with its own protocol
```

The game then needs an address with at least as many ports. Add it in `/setup ports`:

```
25570 play1.example.com
7777-7779 play2.example.com
8000,8005,27015 play3.example.com
```

- They are matched in order: the game's first port gets the first port of the address, and so on. The numbers do not have to be the same.
- In playit, make one TCP+UDP tunnel per row. Its ports are always in a row, so use a list only if you forward ports in another way.
- Games with one port can use these addresses too. The bot picks a shorter one first.
- Some games tell players which port to use. If yours can run on other ports, write `same_ports: true` and pass on `{{PORT}}`, `{{PORT2}}` and so on. It then runs on the ports of the address.

### Sharing one port between servers

`/setup ports` asks whether servers can share a port. Then one of them runs at a time. When a friend starts a server while another one is running on that port, the bot offers a **Switch** button that saves and stops the running one first.

If each game needs its own address, for example because playit gives you one tunnel per game, leave `/setup ports` empty and use `config.yml`:

```yaml
share_ports: true

port_pools:
  minecraft:
    25570: "example.joinmc.link"
  vintagestory:
    25570: "example.gl.at.ply.gg:12345"
```

- In playit, make one tunnel per game, all pointing at that same port. With playit Premium, a single *TCP+UDP* tunnel can serve every game.
- In `/create`, friends can pick a port and see who is on it. If they leave it empty, the bot takes the one with the fewest servers. The server keeps that port.
- If the address is the same for every game, write the ports once: `minecraft: &ports` above the list, then `vintagestory: *ports`.
- A container under `existing` takes part when its port in Unraid is the same number. That does not work for containers on the `host` network or with their own IP address, because the bot cannot see their ports.
- Turning sharing off again does not move servers that already share a port.

## Backups

- `/backup` makes one right away. Every server is also backed up once a day. The newest 3 are kept.
- Minecraft keeps running during a backup. Other games are stopped for a moment, so automatic backups of those wait until the server is stopped.
- `/restore` puts a server back. The files from just before that are moved to `gameservers/_deleted`, so nothing is lost.
- Logs and caches are left out.
- They are in `gameservers/_backups`. To keep them on another disk, fill in **Backups folder** in the container settings. If you installed the bot before that field existed, add a path with the container path `/backups`. Backups made earlier stay where they are, so move them yourself if you want to restore them later.
- Change how often and how many in `config.yml`:

  ```yaml
  backups:
    every_hours: 24   # 0 turns automatic backups off
    keep: 3
  ```

## Updates

- **The bot:** a push to `main` builds a new image. Unraid then shows **apply update** after **Check for Updates**. For automatic updates, use the *CA Auto Update Applications* plugin.
- **The games:** the included templates use the newest version, and check for it when a server starts. Set a fixed version in the template to stop that.

## What friends can and cannot reach

- Commands only work in your Discord server, for people with the role.
- The bot refuses any container it did not create and that `config.yml` does not list. It does not reveal that they exist.
- Friends choose from the templates and fill in the form. Each answer is checked. They cannot set folders, images or other ports, and only upload mods if you allow it.
- A created server gets one folder, its own, plus a limit on memory and CPU. There is no limit on disk space.

Good to know:

- **The bot container itself has full control of Docker**, which amounts to full control of the machine. Keep the token secret, and be careful whose code you merge into this repository, because Unraid runs what it builds.
- **Game servers can reach your home network and the internet**, like any normal container. Mods and plugins, also from CurseForge and Modrinth, are programs that could look up your real IP.
- Anyone with a playit address can try to join. In Minecraft, an operator can run `/whitelist on`.

## Good to know when something is off

- Created servers appear in the Docker tab as `GameBot-<name>`, so a folder plugin can group them, and the bot itself, with the pattern `^GameBot-`. They are marked *3rd Party*. Starting and stopping them there works.
- Deleted worlds are in `gameservers/_deleted`. Remove them yourself when you need the space.
- A server counts as up once the game says it finished loading. If that takes more than 14 minutes, Discord no longer allows a reply to the command, so the bot posts in the channel. If it has no permission to write there, it sends a direct message.
- The bot's log says who did what, and why something failed.
