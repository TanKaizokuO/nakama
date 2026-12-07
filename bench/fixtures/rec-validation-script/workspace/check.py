import json
import sys

data = json.load(open('data.json'))
if data.get('count') != len(data.get('items', [])):
    print('FAIL: count does not match items')
    sys.exit(1)
print('OK')
