# A Class Home Assistant Apps

Home Assistant apps maintained by A Class Plumbing & Electrical Ltd.

## Temperature Logger

Logs temperature sensors and serves a web page with date, weekday, time-of-day and sensor filters, averages, a printable report and CSV export.

To install, add this repository in Home Assistant under Settings > Apps > Install app > Repositories:

    https://github.com/aclassprojects/ha-temperature-logger

Full setup instructions are in [temp_logger/README.md](temp_logger/README.md).

## Releasing a new version

Change the code, raise `version` in `temp_logger/config.yaml` and push to `main`. Home Assistant offers the update the next time it refreshes its app store.
