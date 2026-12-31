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

These come with the bot too. Each needs an address in `/setup ports` with at least this many ports. The usual ports are the best choice: some games do not show up in lists, or cannot be joined, on other ones.

| Game | Address to add | Memory limit | Disk | Good to know |
|---|---|---|---|---|
| 7 Days to Die | `26900-26902` (TCP and UDP) | 12 GB | 17 GB | For players on Steam. Crossplay and anti-cheat can be turned on in the form |
| Colony Survival | `27016` (TCP) | 6 GB | 1 GB | In the public list |
| Conan Exiles | `7777-7778,27015` (UDP) | 16 GB | 5 GB | In the public list. Uses 8 GB even when nobody plays |
| Core Keeper | none | 6 GB | 1 GB | Friends join with the code that the bot shows. Works for players on Steam |
| Factorio | `34197` (UDP) | 4 GB | 1 GB | |
| Project Zomboid | `16261-16262` (UDP) | 11 GB | 8 GB | |
| RuneScape: Dragonwilds | `7777,8888` (UDP) | 8 GB | 9 GB | In the public list. The form asks for your Player ID, from the game's settings |
| Space Engineers | `27016` (UDP) | 12 GB | 15 GB | In the public list. The first start takes 10 to 60 minutes. The CPU needs AVX2 |
| Valheim | `2456-2457` (UDP) | 6 GB | 7 GB | Mods with BepInEx and `/mod-upload` |

- Games in the public list show your home IP address there, whatever tunnel you use, and the game cannot turn that off. That is why their password is required. Friends join with the address from the bot, not from that list.
- Disk space is per server, because each has its own copy of the game. `/delete` keeps the world and removes the game.

### Uploads

`mod_uploads` in `config.yml` decides who may upload: `admins` (the default), `owners` or `nobody`. A mod is a program that runs on your machine and can reach your home network, so choose `owners` only if you trust everyone with the role.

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
options:                   # variables that friends fill in, up to 5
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

A game that keeps its settings in a file of its own, or that is joined with a code, works too. See `files` and `join_code` in the example file.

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
- In playit, make one TCP+UDP tunnel for `7777-7779`, with port count 3 and local port 7777. Its ports are always in a row, so use a list only if you forward ports in another way.
- Games with one port can use these addresses too. The bot picks a shorter one first.
- Some games tell players which port to use. Those only work if the port in the game, on your machine and on the internet is the same number.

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
