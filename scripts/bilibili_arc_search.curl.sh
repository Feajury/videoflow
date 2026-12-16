COOKIES_FILE="${COOKIES_JSON:-$(cd "$(dirname "$0")/../.." && pwd)/golive/cookies.json}"
BILI_MID="${BILI_MID:-<YOUR_MID>}"
COOKIE=$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print("; ".join(f"{k}={v}" for k,v in d.items()))' "$COOKIES_FILE")
curl --url "https://api.bilibili.com/x/space/wbi/arc/search?pn=3&ps=40&tid=0&special_type=&order=pubdate&mid=${BILI_MID}&index=0&keyword=&order_avoided=true&platform=web&web_location=333.1387" \
  -H 'accept: */*' \
  -H 'accept-language: zh-CN,zh;q=0.9' \
  -b "$COOKIE" \
  -H 'origin: https://space.bilibili.com' \
  -H "referer: https://space.bilibili.com/${BILI_MID}/upload/video" \
  -H 'user-agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36'
