# Temperature Logger for Home Assistant

Logs your temperature sensors (and their humidity, where they have it) every 5 minutes and serves a web page where you can:

- see the current temperature of each sensor
- filter by date range, days of the week and time of day (for example Mon-Fri 08:00-18:00)
- see the average, lowest and highest temperature for whatever is filtered
- tick "Show hourly" to list every hour in the filtered range for each sensor
- switch between Temperature and Humidity; every filter, table, chart and report follows the choice
- print the filtered view as a report (or save it as a PDF), and download the readings as CSV

It runs as a local app (what Home Assistant called an "add-on" before 2026) on Home Assistant OS.

## Setting up from scratch

### 1. Put Home Assistant on the Raspberry Pi 5
1. On your computer, install Raspberry Pi Imager.
2. Choose device: Raspberry Pi 5. Choose OS: Other specific-purpose OS > Home assistants and home automation > Home Assistant OS.
3. Write it to the SSD/NVMe drive (preferred) or SD card, fit it to the Pi, connect an Ethernet cable and power on.
4. After a few minutes open http://homeassistant.local:8123 and follow the onboarding. Set the correct location and time zone: the logger uses that time zone for its time-of-day filters.

### 2. Add the Shelly sensors
1. Set each sensor up with the Shelly phone app so it joins the Wi-Fi.
2. In Home Assistant go to Settings > Devices & services. The Shelly devices are normally discovered automatically; otherwise use Add integration > Shelly.
3. Open each temperature sensor and note its entity ID (it looks like `sensor.workshop_temperature`).

### 3. Install this app
1. In Home Assistant go to Settings > Apps > Install app, open the menu (top right) and choose **Repositories**.
2. Add `https://github.com/aclassprojects/ha-temperature-logger`.
3. "Temperature Logger" now appears in the store under "A Class Home Assistant Apps". Install it (the first install takes a few minutes while it builds).
4. Start it, and turn on **Start on boot**, **Watchdog** and **Show in sidebar**. Turn on **Auto update** if you want new versions applied automatically.
5. Open **Temperatures** in the Home Assistant sidebar, press **Settings** (top right), set the site name, choose the sensors, give them names and press Save. Upload the customer's logo there too.

### 4. Open the page
- Inside Home Assistant: the **Temperatures** item in the sidebar.
- From any device on the same network, with no login: http://homeassistant.local:8099

## Trying it before the sensors are installed
Set `demo_data: true` in the app configuration and restart it. The page fills with 60 days of made-up readings. Demo readings live in a separate database and never mix with the real ones. Set it back to `false` to log the real sensors.

## Settings menu
The **Settings** button is on the page when it is opened from the Home Assistant sidebar (so only people with a Home Assistant login can change things). It is hidden on the direct port 8099 page that is used for viewing and reports.

- **Site name**: the page and report title.
- **Customer logo**: shown top left on the page and reports.
- **Import past readings**: add earlier readings from a CSV file, including this app's own "Download readings" file when moving to a new installation.
- **Logging rate**: how often a reading is logged, from every 30 seconds to every hour. Takes effect immediately.
- **Sensors**: display name, temperature sensor and (optional) humidity sensor for each one. The humidity sensor is filled in automatically when the device has one. Typing in the sensor box lists the temperature sensors Home Assistant knows about.

The logging rate is how often the logger records the latest value Home Assistant holds. How often a sensor itself sends a new value is set on the Shelly device, not here. Logging faster than a sensor reports simply records the same value again.

Once you press Save, the Settings menu values take priority over the same values on the app's Configuration tab. The Configuration tab still holds:

| Setting | Meaning |
|---|---|
| `demo_data` | Show made-up readings instead of real ones |
| `settings_on_direct_page` | Also show the Settings button on the port 8099 page (off by default) |
| `site_name`, `poll_seconds`, `sensors` | Starting values, used until Settings is saved for the first time |

## Good to know
- Readings are kept indefinitely in the app's own database, so they are not affected by Home Assistant's 10-day history limit. They are included in Home Assistant backups of this app.
- Logging starts when the app starts; it cannot fill in readings from before then.
- If a sensor is offline, nothing is logged for it during that time and its card on the page shows a warning.
- Day and time filters apply to each reading's own day and time. A window that crosses midnight (for example 22:00 to 06:00) is supported.
- Port 8099 is open to everyone on the local network without a login. To remove that, clear the port number on the app's Configuration tab under Network and use the sidebar link only.
- New versions are published to the GitHub repository. Home Assistant shows an Update button for the app when one is available.
