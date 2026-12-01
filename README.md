# Steam Frame OSC for VRChat

## Reason for this fork

As of writing the current **bleeding-edge** branch for Lepton causes VRChat to launch to a black screen and then close entirely. This fix still works for the current Stable Lepton branch. 

This fork is essentially just the parts of the original that route OSC into the game and removes the old C++ eye tracking binary and all references too it. I have tested it with the [SlimeVR-Server](https://github.com/SlimeVR/SlimeVR-Server), specifically the [one from Steam](https://store.steampowered.com/app/3245490/SlimeVR/) and a few forks of the [Babble Frame Runtime](https://github.com/Project-Babble/Babble-Frame-Runtime).



## AI USE DISCLOSURE

Claude 5.5 Sonnet was used to remove unneeded code in helper/daemon.py and helper/runtime.py relating to the frame-eye C++ tracking binary, adding lots of comments to the same files to make them a lot easier to read, and to generally point me in the right direction when modifying the install.sh and build.sh scripts. I figured best case scenario this gets fixed by Valve or VRChat in 2 weeks so why not. 

## How to Use:

### Install

Enable Developer Mode on the Frame, then run as the SteamOS user:

```bash
curl -fL https://github.com/TirantRex/Steam-Frame-VRChat-OSC/archive/refs/heads/main.tar.gz -o frame-vrchat-osc.tar.gz &&
tar -xzf frame-vrchat-osc.tar.gz &&
bash Steam-Frame-VRChat-OSC-main/install.sh
```

Launch VRChat, enable **Action Menu → Options → OSC → Enabled**.
After installing or updating, fully close and reopen VRChat.

### Uninstall

```bash
curl -fsSL https://raw.githubusercontent.com/TirantRex/Steam-Frame-VRChat-OSC/main/uninstall.sh | bash
```

or

```bash
bash ~/.local/share/frame-vrchat-osc/uninstall.sh
```

### Build from source

```bash
curl -fL https://github.com/TirantRex/Steam-Frame-VRChat-OSC/archive/refs/heads/main.tar.gz -o frame-vrchat-osc.tar.gz &&
tar -xzf frame-vrchat-osc.tar.gz &&
bash Steam-Frame-VRChat-OSC-main/build.sh
```

Run `bash install.sh` to install the rebuilt binaries.
