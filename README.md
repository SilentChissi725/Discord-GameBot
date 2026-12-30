# Discord GameBot

A Discord bot that lets friends create, start and stop game servers on your Unraid machine. One container, no open ports, no web page.

| Command | What it does |
| --- | --- |
| `/servers` | Lists the servers, their state and address |
| `/create` | Makes a new server from a template |
| `/start` `/stop` `/restart` | Power, for any listed server |
| `/delete` | Removes a server you made. The world is kept |

## Setup

### 1. GitHub builds the image

1. Make this repository public: **Settings > General > Danger Zone > Change visibility**. No passwords are stored in it, and Unraid can then download from it.
2. Open the **Actions** tab and wait for "Build image" to turn green.
3. On your GitHub profile open **Packages > discord-gamebot > Package settings** and set its visibility to **Public** too.

### 2. Discord

1. At <https://discord.com/developers/applications> choose **New Application**.
2. Under **Bot**, choose **Reset Token** and copy it. Turn **Public Bot** off.
3. Open this link with your Application ID filled in, and add the bot to your server:
   `https://discord.com/oauth2/authorize?client_id=APPLICATION_ID&scope=bot+applications.commands&permissions=0`
4. In Discord, turn on **User Settings > Advanced > Developer Mode**.
5. Make a role for the friends who may use the bot. Right-click the role and your server to copy both IDs.

### 3. Unraid

1. Open the Unraid terminal and paste:

   ```
   wget -O /boot/config/plugins/dockerMan/templates-user/my-gamebot.xml https://raw.githubusercontent.com/SilentChissi725/Discord-GameBot/main/unraid/gamebot.xml
   ```

2. Go to **Docker > Add Container** and pick **gamebot** under **Template**.
3. Fill in the token and IDs, then **Apply**.

It now sits in the Docker tab like any other container, with start, stop, logs and update.

### 4. Your servers and playit

Open `/mnt/user/appdata/gamebot/config.yml`. Changes apply right away.

- **Servers you already have:** add their exact container names under `existing`. `address` is what friends type to join, and the bot only displays it.
- **New servers:** the bot only uses the ports under `port_pools`, so your tunnels stay the same. Each port is one slot, and friends can pick one in `/create`. In playit, make a tunnel to each port on your Unraid machine and write its address next to it. Minecraft needs TCP. Vintage Story needs TCP and UDP.
- **Games:** copy a block under `templates` to add another one.

### Sharing one port between servers

Set `share_ports: true` to let several servers use the same port, with one of them running at a time. When a friend starts a server while another one is running on that port, the bot offers a **Switch** button that saves and stops the running one first.

To share a port between different games, use the same port number in each game's pool:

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

## Updates

- **The bot:** a push to `main` builds a new image. Unraid then shows **apply update** after **Check for Updates**. For automatic updates, use the *CA Auto Update Applications* plugin.
- **The games:** the included templates use the newest version, and check for it when a server starts. Set a fixed version in the template to stop that.

## What friends can and cannot reach

- Commands only work in your Discord server, for people with the role.
- The bot refuses any container it did not create and that `config.yml` does not list. It does not reveal that they exist.
- Friends choose a template, a name and a Minecraft username. They cannot set folders, images, ports or settings, or upload files.
- A created server gets one folder, its own, plus a limit on memory and CPU. There is no limit on disk space.

Good to know:

- **The bot container itself has full control of Docker**, which amounts to full control of the machine. Keep the token secret, and be careful whose code you merge into this repository, because Unraid runs what it builds.
- **Game servers can reach your home network and the internet**, like any normal container. If you add mods or plugins, use ones you trust. They could look up your real IP.
- Anyone with a playit address can try to join. In Minecraft, an operator can run `/whitelist on`.

## Good to know when something is off

- Created servers appear in the Docker tab as `game-<name>` and are marked *3rd Party*. Starting and stopping them there works.
- Deleted worlds are in `gameservers/_deleted`. Remove them yourself when you need the space.
- Vintage Story has no setting for the first admin. Open the console as described [here](https://github.com/ich777/docker-vintage-story#readme) and type `/op PlayerName`.
- The bot's log says who did what, and why something failed.
