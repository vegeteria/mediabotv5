import json
import os
import re
import urllib.parse
import urllib.request
from collections import defaultdict
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(env_file):
        with open(env_file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip("'\"")
                    if k not in os.environ:
                        os.environ[k] = v
JELLYFIN_URL = os.getenv("JELLYFIN_URL", "http://localhost:8096").rstrip('/')
API_KEY = os.getenv("JELLYFIN_API_KEY")

if not API_KEY:
    print("❌ ERROR: JELLYFIN_API_KEY is not set in your .env file!")
    exit(1)

HEADERS = {
    'Authorization': f'MediaBrowser Token="{API_KEY}", Client="AutoMerger", Device="Script", DeviceId="AutoMerger123", Version="2.0"',
    'Content-Type': 'application/json'
}

_USER_ID = None


def get_user_id():
    """Return an admin user id so Jellyfin 12+ /Items queries return proper items.

    Without userId, Jellyfin 12 may substitute BoxSet collections for items
    that belong to those collections (e.g. series added to collections).
    """
    global _USER_ID
    if _USER_ID:
        return _USER_ID
    try:
        req = urllib.request.Request(f"{JELLYFIN_URL}/Users", headers=HEADERS)
        with urllib.request.urlopen(req, timeout=30) as resp:
            users = json.loads(resp.read().decode('utf-8'))
        for user in users or []:
            if (user.get('Policy') or {}).get('IsAdministrator'):
                _USER_ID = user.get('Id')
                break
        if not _USER_ID and users:
            _USER_ID = users[0].get('Id')
    except Exception as e:
        print(f"Warning: could not resolve Jellyfin user id: {e}")
    return _USER_ID


def _same_id(a, b):
    return str(a or '').replace('-', '').lower() == str(b or '').replace('-', '').lower()


def _get_items(params):
    try:
        params = dict(params)
        user_id = get_user_id()
        if user_id:
            params['userId'] = user_id
        query = urllib.parse.urlencode(params)
        url = f"{JELLYFIN_URL}/Items?{query}"
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            return data.get('Items', [])
    except Exception as e:
        print(f"Error fetching items: {e}")
        return []

def get_all_series():
    items = _get_items({
        'Recursive': 'true',
        'IncludeItemTypes': 'Series',
        'Fields': 'Id,Name,Type'
    })
    return [item for item in items if item.get('Type') == 'Series']

def get_episodes(series_id):
    items = _get_items({
        'Recursive': 'true',
        'ParentId': series_id,
        'IncludeItemTypes': 'Episode',
        'Fields': 'ParentIndexNumber,IndexNumber,Path,Name,MediaSources,SeriesId'
    })
    return [
        item for item in items
        if not item.get('SeriesId') or _same_id(item.get('SeriesId'), series_id)
    ]

def get_all_movies():
    return _get_items({
        'Recursive': 'true',
        'IncludeItemTypes': 'Movie',
        'Fields': 'ProviderIds,ProductionYear,Path,Name,MediaSources'
    })

def extract_episode_info(item):
    s = item.get('ParentIndexNumber')
    e = item.get('IndexNumber')
    if s is None or e is None:
        path = item.get('Path', '')
        match = re.search(r'[sS](\d+)[eE](\d+)', path)
        if match:
            s = int(match.group(1))
            e = int(match.group(2))
    return s, e

def normalize_path(path):
    return path.replace('\\', '/').strip() if path else ""

def merge_ids(ids):
    query = urllib.parse.urlencode({'Ids': ",".join(ids)})
    endpoint = f"{JELLYFIN_URL}/Videos/MergeVersions?{query}"
    try:
        req = urllib.request.Request(endpoint, headers=HEADERS, data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status in (200, 204)
    except Exception as e:
        print(f"Error merging {ids}: {e}")
        return False

def check_already_merged(items):
    detected_paths = {normalize_path(i.get('Path')) for i in items if i.get('Path')}
    for item in items:
        sources = item.get('MediaSources', [])
        if len(sources) > 1:
            known_paths = {normalize_path(src.get('Path')) for src in sources if src.get('Path')}
            if detected_paths.issubset(known_paths):
                return True
    return False

def source_root(path):
    """Return the mount root prefix so versions never merge across GDrive/Teldrive."""
    normalized = normalize_path(path)
    parts = [p for p in normalized.split('/') if p]
    if normalized.startswith('/'):
        return '/' + '/'.join(parts[:3])
    return '/'.join(parts[:3])


def run_auto_merger():
    total_merged = 0

    print("\n📺 Starting Auto-Merger scan for TV SHOWS...")
    series_list = get_all_series()

    for series in series_list:
        series_id = series['Id']
        series_name = series['Name']
        episodes = get_episodes(series_id)
        
        grouped = defaultdict(list)
        for ep in episodes:
            s, e = extract_episode_info(ep)
            if s is not None and e is not None:
                root = source_root(ep.get('Path', ''))
                grouped[(root, f"S{s:02d}E{e:02d}")].append(ep)

        for (root, ep_key), items in grouped.items():
            if len(items) < 2 or check_already_merged(items):
                continue

            ids_to_merge = [i['Id'] for i in items]
            print(f"🔄 Merging {series_name} - {ep_key} ({root}) ({len(ids_to_merge)} versions)...")
            
            if merge_ids(ids_to_merge):
                total_merged += 1
                print("   ✅ Success")
            else:
                print("   ❌ Failed")

    print(f"\n🎉 Auto-Merger complete! Merged {total_merged} total groups of media.")

if __name__ == "__main__":
    run_auto_merger()
