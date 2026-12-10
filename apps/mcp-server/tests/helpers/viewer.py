import base64
import gzip
import json
from urllib.parse import urlsplit


CATALOG_SATELLITE = {
    "norad_id": "25544",
    "name": "ISS",
    "omm": [
        {
            "OBJECT_NAME": "ISS (ZARYA)",
            "OBJECT_ID": "1998-067A",
            "EPOCH": "2021-06-05T07:19:36.128928",
            "MEAN_MOTION": 15.48957534,
            "ECCENTRICITY": 0.0003508,
            "INCLINATION": 51.6455,
            "RA_OF_ASC_NODE": 41.4969,
            "ARG_OF_PERICENTER": 68.0432,
            "MEAN_ANOMALY": 78.3395,
            "EPHEMERIS_TYPE": 0,
            "CLASSIFICATION_TYPE": "U",
            "NORAD_CAT_ID": 25544,
            "ELEMENT_SET_NO": 999,
            "REV_AT_EPOCH": 28675,
            "BSTAR": 7.0541e-5,
            "MEAN_MOTION_DOT": 3.432e-5,
            "MEAN_MOTION_DDOT": 0,
        }
    ],
}


def scene(url):
    encoded = urlsplit(url).fragment.removeprefix("v1.")
    return json.loads(
        gzip.decompress(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    )


def text(response):
    return " ".join(c.text for c in response.content if c.type == "text")
