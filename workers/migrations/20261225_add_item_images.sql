-- 详情页配图：items.images_json 保存抽取并清洗后的图片 URL 数组
ALTER TABLE items ADD COLUMN images_json TEXT NOT NULL DEFAULT '[]';
