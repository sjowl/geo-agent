import pandas as pd

df = pd.read_csv(r"<project-root>\data\data\raw.poi.csv", encoding="utf-8")

#查看基础信息
print("原始条数:",len(df))
print(df.info() )
print(df.isnull().sum())

#删除{名称、经纬度}为空的记录
#df=df.dropna(subset=["name","lon","lat"])

#同一地点多条重复-去重
df=df.drop_duplicates(subset=["name","lon","lat"])

#清空字符串、异常文字
df["rating"]=df["rating"].replace("",None)
df["cost"]=df["cost"].replace("",None)

#经纬度转浮点型
df["lon"]=df["lon"].astype(float)
df["lat"]=df["lat"].astype(float)

# 只看address这一列，有空就删掉这一行
df = df.dropna(subset=["address"], ignore_index=True)
df.to_csv("clean_poi.csv", index=False, encoding="utf-8-sig")

#保存清洗好的数据
df.to_csv(r"<project-root>\data\data\raw.poi.csv",index=False,encoding="utf-8")
print("清洗完成，剩余:",len(df),"条")

