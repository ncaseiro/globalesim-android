"""After an iPhone build: delete the temporary "Created via API" Development certificates.

Every GitHub build makes a new Development certificate to sign the archive (the App Store copy is signed by the
cloud-managed Distribution certificate, which this never touches). Apple allows only a few, so without this the
builds stop with "Your account has reached the maximum number of certificates".
Reads the same secrets as the build: KEY_ID, ISSUER_ID, KEY_P8.
"""
import json, os, sys, time, urllib.request
import jwt  # pyjwt[crypto]

kid, iss, p8 = (os.environ.get(k, "").strip() for k in ("KEY_ID", "ISSUER_ID", "KEY_P8"))
if "PRIVATE KEY" in kid and "PRIVATE KEY" not in p8: kid, p8 = p8, kid
kid = "".join(kid.split()); iss = "".join(iss.split())
if not (kid and iss and "PRIVATE KEY" in p8): print("no Apple key — nothing to clean"); sys.exit(0)
tok = jwt.encode({"iss": iss, "iat": int(time.time()), "exp": int(time.time()) + 600, "aud": "appstoreconnect-v1"},
                 p8 + "\n", algorithm="ES256", headers={"kid": kid, "typ": "JWT"})
def call(method, path):
    r = urllib.request.Request("https://api.appstoreconnect.apple.com" + path, method=method, headers={"Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(r, timeout=30) as f: body = f.read()
    return json.loads(body) if body else {}
certs = call("GET", "/v1/certificates?limit=200&fields[certificates]=certificateType,name,displayName")["data"]
dev = [c for c in certs if c["attributes"].get("certificateType") in ("DEVELOPMENT", "IOS_DEVELOPMENT")]
for c in dev:
    try: call("DELETE", f"/v1/certificates/{c['id']}"); print("removed temporary Development certificate", c["id"])
    except Exception as e: print("could not remove", c["id"], e)
print(f"done — {len(dev)} temporary certificate(s) removed; Distribution certificates kept")
