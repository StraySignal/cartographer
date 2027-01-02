# Cartographer

TUI network scanner, a terminal take on Advanced IP Scanner. Sweeps a subnet and lists IP, hostname (DNS, mDNS, NetBIOS), MAC, manufacturer (OUI), RTT and open common ports. Runs unprivileged; MACs come from the kernel neighbour table, so hosts that drop ICMP still show up.

    cartographer                          # sweeps every connected network (LAN, VPN, ...)
    cartographer 10.0.0.0/24 192.168.1.0/24   # only these networks
    cartographer --auto 172.16.5.0/24     # connected networks plus these
    cartographer --no-ports

The network box in the UI takes the same thing: comma or space separated CIDRs or IPs, and `auto` for the connected networks (`auto, 172.16.5.0/24` = defaults plus one more). Press Enter or `s` to rescan. Each network is capped at 4096 addresses.

The panel on top maps every address: a coloured block answered, dithered ones are being called now, a small square stayed silent. Large networks get smaller marks, down to one dot per address. The radar next to it shows what answered, with quick replies near the middle (the direction means nothing). Each device gets a shape and colour for what it most likely is, guessed from its name, its maker and its open ports:

    ■ camera   ◆ network gear   ▲ server   ▼ computer   ● phone or tablet
    ◇ TV, speaker or console   ○ smart home   □ printer   ? no idea

These are guesses, and this scan does not go looking for cameras. For that, use the sweep below. No reply does not prove an address is unused either: some devices ignore ping.

Keys: left and right scroll the list sideways, s scan, x stop, / filter, e export CSV to ~ (with who took the scan and when), p toggle port probe, a fold the map away for just the list and again to bring it back, click a header to sort, q quit.
Install: run `./cartographer.sh` once. It builds `.venv` itself (uv if present, else python3 -m venv; Debian needs `python3-venv`) and, on an interactive run, asks whether to install a `cartographer` command system-wide (symlink in /usr/local/bin via sudo, or ~/.local/bin without sudo). Answer `never` to stop the prompt. `./cartographer.sh --install` / `--uninstall` do it by hand.

The block of dots at the top right holds who took the scan: computer name (first 8 characters), IP, MAC, date and time. It survives a phone photo and some compression, and repairs small damage. To read one: `uv run --with opencv-python-headless python -m cartographer.readcode photo.jpg`. It is Cartographer's own code, so ordinary QR apps will not see it, but anyone with this program can read it: crop it out before posting a screenshot. Windows under 28 rows show the name and time in words instead. The same details go into every CSV export. The barcode beside it is drawn from them too, but only for looks.

Update: `cartographer update` pulls the newest version of the branch it is on, and moves to the main one if that branch was merged and removed. It brings the Python packages up to date too. It stops if files were changed here. A copy that was not cloned with git gets swapped for a fresh clone of the main version after asking, and the old one is kept next to it.

## Camera and sensor sweep

    cartographer sweep                        # everything below, on one live screen
    cartographer sweep --seconds 180          # listen for longer
    cartographer sweep --no-listen            # leave Wi-Fi connected, no sudo

`sweep` (or `--sweep`) checks the network, the Wi-Fi in range and Bluetooth, then listens to every channel, with a running list of what it found and why. `f` homes in on the selected device: a diamond closes in as its signal gets louder, which is a rough distance and not a direction. `t` there gives a rough direction: hold the laptop at your chest and turn right in one slow, even circle, and your body blocks what comes from behind. Walls reflect signal, so treat it as a hint. `g` logs the selected device, from the list or while homing in: one line in `~/cartographer-signals.csv` with the time, address, network, signal and reasons. Listening asks for your sudo password up front and disconnects your Wi-Fi while it runs, then puts it back. Without a suitable card, or over SSH, that step is skipped and the screen says so.

The same checks as plain text:

    cartographer --camera-sweep               # or --security-sweep, same thing
    cartographer --camera-sweep --csv out.csv # also save the device list

For checking a rental or hotel room. Prints a report instead of opening the TUI, takes about a minute, and needs only python3 (no venv, no root, no internet). By default it sweeps only the Wi-Fi you are on, never a VPN. Every verdict comes with its reasons.

What it looks for:

- Cameras: makers (Ring, Blink, Arlo, Wyze, Nest, Hikvision, Dahua, Reolink and others), RTSP video, ONVIF, HomeKit, UPnP, the PPPP protocol of cheap Wi-Fi cameras, recorder ports and recording software.
- Sound: Minut, NoiseAware, Roomonitor, Alertify, Party Squasher, plus speakers with microphones (Echo, Nest, HomePod).
- Locks, motion and occupancy: smart locks, thermostats, alarm systems, HomeKit sensors, smart home hubs.
- In radio range: camera-like Wi-Fi network names, hidden networks, and Bluetooth LE devices by their registered company IDs.

### Phone link

`P` in the sweep links an iPhone running Cartographer's companion app (not published yet). The phone shows the finds, homes in on one, measures the angle while you turn with it, and shares the log. Early work: homing in and the direction have worked on real cameras with one laptop and one phone. The direction is still a rough guess, and `w` below has not been tried with the app yet.

- `b`: over the phone's own hotspot, through Bluetooth. Pair the phone once (`a`) and turn the hotspot on. The Wi-Fi card stays free, so this is the better one.
- `w`: the laptop hosts a small Wi-Fi network. For laptops without Bluetooth. It goes away during a sweep and comes back after it, and homing in works on channels 1 to 11 only.

Scan the code with the app, compare the number on both screens and press `y`. A code works for one phone and five minutes. The connection is encrypted, the app accepts only this laptop's certificate, and the laptop answers only on the link's own address. The previous connection comes back when you unlink (`u`) or quit. Linux only, needs NetworkManager, BlueZ, `openssl`, `qrencode` and sudo.

### Not on the Wi-Fi, or looking past it

    cartographer --camera-sweep --listen [SECONDS]  # default 90
    cartographer --camera-sweep --find 12:34:56:78:9a:bc

`--listen` hears the devices on every Wi-Fi network in range, including ones you have not joined, such as a host's private network. It flags camera makers and devices that send a steady stream like a live camera, with signal strength. `--find` is a live signal meter for walking around with one address. Linux only, needs `iw`, sudo and a card with monitor mode, and disconnects your Wi-Fi while it runs. With no connection at all, `--camera-sweep` checks Wi-Fi and Bluetooth in range and then starts listening by itself.

It is receive-only and reads just the unencrypted frame headers (who, to which access point, how loud, how much). It does not read, decrypt or save contents. It will hear the neighbours too. A card only decodes the Wi-Fi generations it supports, so an old one misses some traffic.

It only identifies devices. It never logs in, tries passwords or opens a video stream. Use it on networks you have been given access to.

It can never prove a place is clean. It misses cameras on another network, asleep, wired to a recorder, recording to a memory card or on a cellular link, and Zigbee, Z-Wave and 433 MHz sensors. It warns when the network seems to hide devices from each other. Noise sensors with no recognisable name show up as an unidentified gadget. Search by eye and flashlight too.

| | Network sweep | Wi-Fi in range | Bluetooth |
|---|---|---|---|
| Linux | yes | yes, with NetworkManager | yes, with BlueZ, Bluetooth on and a 4.0 or newer radio |
| macOS | yes | partial, macOS hides names from Terminal | no |

The macOS side has been tested only against sample command output so far.

Some of the setup-hotspot name patterns were informed by [RoomSweep](https://github.com/Zeshan495/roomsweep).

Tests: `python3 -m unittest discover`

## Requirements

Requires python3, `ip`, `ping`. The full manufacturer list comes from /usr/share/ieee-data/oui.txt (Debian/Ubuntu package ieee-data) or /usr/share/hwdata/oui.txt (Arch, Fedora); without it only a built-in list of camera, gadget and phone makers is used. Optional: avahi-resolve for mDNS names.
