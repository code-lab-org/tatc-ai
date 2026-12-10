from datetime import datetime, timedelta, timezone


def scenario():
    start = datetime(2026, 10, 7, tzinfo=timezone.utc)
    end = start + timedelta(hours=1)
    return {
        "satellites": [
            {
                "name": "Equatorial study satellite",
                "orbit": {
                    "type": "circular",
                    "mean_altitude": 550000,
                    "inclination": 0,
                    "epoch": start.isoformat(),
                },
                "instruments": [{"name": "Sensor", "field_of_regard": 120}],
            }
        ],
        "points": [{"name": "North pole", "latitude": 90, "longitude": 0}],
        "start_time": start.isoformat(),
        "end_time": end.isoformat(),
        "display_step_seconds": 120,
    }
