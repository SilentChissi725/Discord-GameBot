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
2. Under **Installation**, set **Install Link** to **None**. Then turn **Public Bot** off under **Bot**, so that only you can add it.
3. Under **Bot**, choose **Reset Token** and copy the token. Keep it secret.
4. Open this link with your Application ID filled in, and add the bot to your Discord server:
   `https://discord.com/oauth2/authorize?client_id=APPLICATION_ID&scope=bot+applications.commands&permissions=3072`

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

What you choose there wins over the container settings and `config.yml`. `config.yml` is still there for things like own games, mod uploads and how often backups are made.

## Games and mods

These games come with the bot and are updated with it: Minecraft (Paper or Vanilla), Minecraft with mods, CurseForge modpacks, Modrinth modpacks, and Vintage Story with mods.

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

### Uploads

`mod_uploads` in `config.yml` decides who may upload: `admins` (the default), `owners` or `nobody`. A mod is a program that runs on your machine and can reach your home network, so choose `owners` only if you trust everyone with the role.

Discord limits the size of uploads. Put bigger files straight into the server's `mods`, `plugins` or `Mods` folder.

### Changing a built-in game

Name only what differs, in `config.yml`:

```yaml
templates:
  minecraft:
    memory: 9g
    env: {MEMORY: 8G, MAX_PLAYERS: 10}
  vintage-story: false     # hide it
```

It counts for new servers. For an existing one, open `/settings` and submit the form.

### Adding a game

Find it in Unraid's **Apps** and open its template or its Docker page. Then add a block:

```yaml
port_pools:
  mygame:
    25570: "play1.example.com"

templates:
  my-game:
    label: My Game
    image: someone/my-game       # "Repository" in Unraid
    data: /data                  # container path with the world. Several: [/one, /two]
    port: 7777                   # container port
    protocols: [udp]
    port_pool: mygame
    memory: 6g
    env:                         # variables, as on the app's page
      SERVER_PASSWORD: secret
    options:                     # up to 5 questions for the form
      DIFFICULTY:
        label: Difficulty
        choices: {easy: Easy, hard: Hard}
      WORLD_NAME:
        label: World name
        default: World
        match: '[A-Za-z0-9 ]{1,30}'
    mods: {folder: mods, files: [.zip]}   # only if it has mods; the folder inside "data"
```

The name of each option is the container variable that it sets. The built-in games in [templates.yml](templates.yml) are good examples. Games that need several ports are not supported.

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
- They are in `gameservers/_backups`. To keep them on another disk, add a path to the container with the container path `/backups`.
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
