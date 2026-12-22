import pandas as pd
import pymysql

# 空值处理函数
def safe(v):
    return None if pd.isna(v) else v

# 数据库连接信息，改成你自己的
conn = pymysql.connect(
    host="localhost",
    user="root",
    password="1027696",
    database="yanji_tour",
    charset="utf8mb4"
)
cur = conn.cursor()

# 读取刚刚生成好的、带坐标+评分+人均的csv
df = pd.read_csv("poi_with_geo.csv")

sql = """
INSERT INTO poi_info (name, type, address, lon, lat, rating, cost)
VALUES (%s, %s, %s, %s, %s, %s, %s)
"""

count = 0
for idx, row in df.iterrows():
    val = (
        safe(row["name"]),
        safe(row["type"]),
        safe(row["address"]),
        safe(row["lon"]),
        safe(row["lat"]),
        safe(row["rating"]),
        safe(row["cost"])
    )
    cur.execute(sql, val)
    count += 1

conn.commit()
cur.close()
conn.close()
print(f"✅ 全部完成，一共写入 {count} 条数据！")