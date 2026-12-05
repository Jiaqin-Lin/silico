---
name: explore-code
description: 在仓库里定位入口、数据流和关键约束，先读再答。
---
# Explore code

When this skill is loaded:

1. Start from the file or symbol the user named. If the location is unclear,
   list the directory before reading files one by one.
2. Read the smallest relevant ranges first. Use `offset` and `limit` instead of
   printing a whole file.
3. Follow imports and call sites only as far as needed to answer the question.
4. Report the files you read and the exact paths you cite. Do not guess at code
   you have not read.
