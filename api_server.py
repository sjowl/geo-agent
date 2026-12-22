import pandas as pd
import requests
import time
import os

AMAP_KEY = os.getenv("GAODE_KEY")
CITY = "延吉市"

def safe(v):
    return None if pd.isna(v) else v

df = pd.read_csv("data/data/clean_poi.csv")
# 新建三列
df["lon"] = None
df["lat"] = None
df["rating"] = None
df["cost"] = None

success_geo = 0
success_rating_cost = 0
fail_count = 0

for idx, row in df.iterrows():
    name = safe(row["name"])
    addr = safe(row["address"])
    full_keyword = f"{name} {addr}"
    try:
        # 用POI搜索接口（extensions=all才会返回biz_ext里面的评分人均）
        url = "https://restapi.amap.com/v3/place/text"
        params = {
            "key": AMAP_KEY,
            "keywords": full_keyword,
            "city": CITY,
            "citylimit": "true",
            "extensions": "all" # 关键！all才返回深度信息：rating cost
        }
        res = requests.get(url, params=params, timeout=6)
        res_json = res.json()
        if res_json["status"] == "1" and len(res_json["pois"]) > 0:
            poi = res_json["pois"][0]
            # 经纬度
            lonlat = poi["location"].split(",")
            df.loc[idx, "lon"] = float(lonlat[0])
            df.loc[idx, "lat"] = float(lonlat[1])
            success_geo +=1
            # 评分、人均，在biz_ext里面
            biz_ext = poi.get("biz_ext", {})
            r = biz_ext.get("rating")
            c = biz_ext.get("cost")
            if r:
                df.loc[idx, "rating"] = r
            if c:
                df.loc[idx, "cost"] = c
            if r or c:
                success_rating_cost +=1
        else:
            fail_count +=1
        time.sleep(0.15)
    except Exception as e:
        print(f"第{idx}行失败：{full_keyword}，错误：{e}")
        fail_count +=1
        continue

# 覆盖生成 poi_with_geo.csv
df.to_csv("data/poi_with_geo.csv", index=False, encoding="utf-8-sig")
print(f"✅ 经纬度成功：{success_geo} 条")
print(f"✅ 拿到评分/人均：{success_rating_cost} 条")
print(f"❌ 匹配失败：{fail_count} 条")
print("文件已保存：data/data/poi_with_geo.csv")