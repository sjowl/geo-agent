import requests
import pandas as pd
import os
import time

os.makedirs("./data/raw", exist_ok=True)

AMAP_KEY = os.getenv("AMAP_KEY")
city = "延吉市"
type_list = ["110100", "050000", "140100"]  # 景点、餐饮、酒店

all_data = []

for poi_type in type_list:
    page = 1
    while True:
        url = "https://restapi.amap.com/v5/place/text"

        params = {
            "key": AMAP_KEY,
            "keywords": "",
            "types": poi_type,
            "region": city,
            "page_size": 25,
            "page_num": page,
            "output": "json"
        }
        time.sleep(1.2)
        res = requests.get(url, params=params)
        json_data = res.json()
        if json_data["status"] != "1":
            print("接口报错：", json_data["info"])
            break
        pois = json_data["pois"]
        if len(pois) == 0:
            break
        for p in pois:
            row = {
                "name": p.get("name"),
                "type": p.get("type"),
                "lon": p.get("lon"),
                "lat": p.get("lat"),
                "address": p.get("address"),
                "rating": p.get("rating"),
                "cost": p.get("cost")
            }
            all_data.append(row)
        page += 1

# 保存原始数据
df_raw = pd.DataFrame(all_data)
df_raw.to_csv("./data/raw.poi.csv", index=False, encoding="utf-8-sig")
print("原始POI保存完成，共", len(df_raw), "条")