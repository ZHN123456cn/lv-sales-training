-- LV 销售培训系统 MySQL 表结构（幂等：CREATE TABLE IF NOT EXISTS）。
--
-- 为什么要有这个文件：
--   此前建表全靠一次性脚本和手工操作，没有版本化的 schema。新环境要
--   从零复现只能读代码猜，CI 也因此无法起库。优化轮次把 schema 固化
--   成文件，CI 与本地都用同一份。
--
-- 与线上库的差异（有意为之）：
--   - 不写 AUTO_INCREMENT 起始值，让各环境自己从 1 开始
--   - 字符集排序规则用 utf8mb4_unicode_ci（线上是 utf8mb4_0900_ai_ci，
--     后者只在 MySQL 8.0 可用，CI 用 MySQL 8 但本地 MariaDB 可能不支持）
--
-- 用法：
--   mysql -u root -p lv_sales_training < backend/scripts/schema.sql
--   python backend/scripts/ingest_knowledge.py   # 灌知识库切片

CREATE TABLE IF NOT EXISTS `sales_trainees` (
  `trainee_id` int NOT NULL AUTO_INCREMENT,
  `name` varchar(200) NOT NULL,
  `student_id` varchar(64) DEFAULT NULL COMMENT '学号',
  `class_name` varchar(200) DEFAULT NULL,
  `created_at` datetime DEFAULT NULL,
  PRIMARY KEY (`trainee_id`),
  UNIQUE KEY `name` (`name`),
  KEY `idx_trainee_student_id` (`student_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `scenarios` (
  `scenario_id` varchar(100) NOT NULL,
  `name` varchar(300) NOT NULL,
  `description` text,
  `training_goal` text,
  `key_skills` text,
  `difficulty` varchar(50) DEFAULT NULL,
  `is_active` tinyint NOT NULL DEFAULT '1',
  `created_at` datetime DEFAULT NULL,
  PRIMARY KEY (`scenario_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `customer_profiles` (
  `customer_profile_id` varchar(100) NOT NULL,
  `scenario_id` varchar(100) NOT NULL,
  `name` varchar(200) NOT NULL,
  `persona_type` varchar(100) DEFAULT NULL,
  `background` text,
  `surface_behavior` text,
  `hidden_needs` text,
  `budget_range` varchar(200) DEFAULT NULL,
  `style_preference` text,
  `main_concerns` text,
  `objection_triggers` text,
  `information_release_rules` text,
  `state_transition_rules` text,
  `success_conditions` text,
  `difficulty` varchar(50) DEFAULT NULL,
  `is_active` tinyint NOT NULL DEFAULT '1',
  `created_at` datetime DEFAULT NULL,
  PRIMARY KEY (`customer_profile_id`),
  KEY `idx_profile_scenario` (`scenario_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `sessions` (
  `session_id` int NOT NULL AUTO_INCREMENT,
  `trainee_id` int NOT NULL,
  `scenario_id` varchar(100) NOT NULL,
  `customer_profile_id` varchar(100) NOT NULL,
  `attempt_no` int NOT NULL,
  `started_at` datetime DEFAULT NULL,
  `ended_at` datetime DEFAULT NULL,
  `status` varchar(50) DEFAULT NULL,
  `agent_session_id` varchar(100) DEFAULT NULL,
  PRIMARY KEY (`session_id`),
  KEY `idx_sessions_trainee` (`trainee_id`),
  KEY `idx_sessions_scenario` (`scenario_id`),
  KEY `idx_agent_session` (`agent_session_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `turns` (
  `turn_id` int NOT NULL AUTO_INCREMENT,
  `session_id` int NOT NULL,
  `turn_index` int NOT NULL,
  `sales_message` text,
  `customer_message` text,
  `state_before` text,
  `state_after` text,
  `state_source` varchar(16) DEFAULT NULL COMMENT 'state_after 来源：model/derived/carried',
  `emotion` text,
  `revealed_info` text,
  `objection` text,
  `sales_signal` text,
  `created_at` datetime DEFAULT NULL,
  PRIMARY KEY (`turn_id`),
  UNIQUE KEY `uq_turn` (`session_id`,`turn_index`),
  KEY `idx_turns_session` (`session_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `coach_reports` (
  `report_id` int NOT NULL AUTO_INCREMENT,
  `trainee_id` int NOT NULL,
  `scenario_id` varchar(100) NOT NULL,
  `session_id` int NOT NULL,
  `report_type` varchar(100) DEFAULT NULL,
  `total_score` double DEFAULT NULL,
  `dimension_scores` text,
  `strengths` text,
  `weaknesses` text,
  `evidence_quotes` text,
  `rewrite_suggestions` text,
  `growth_summary` text,
  `markdown_report` text,
  `citations` json DEFAULT NULL COMMENT '评估时注入的知识库切片（JSON）',
  `created_at` datetime DEFAULT NULL,
  PRIMARY KEY (`report_id`),
  KEY `idx_reports_session` (`session_id`),
  KEY `idx_reports_trainee` (`trainee_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `rag_chunks` (
  `chunk_id` varchar(64) NOT NULL,
  `source_path` varchar(255) DEFAULT NULL,
  `title` varchar(255) DEFAULT NULL,
  `heading_path` varchar(512) DEFAULT NULL,
  `category` varchar(64) DEFAULT NULL,
  `document_id` varchar(255) DEFAULT NULL,
  `tags` json DEFAULT NULL,
  `scenario_ids` json DEFAULT NULL,
  `content` mediumtext NOT NULL,
  `vector` mediumblob NOT NULL,
  `embedding_model` varchar(64) NOT NULL DEFAULT 'hash-ngram-1024',
  `created_at` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`chunk_id`),
  KEY `idx_rag_source` (`source_path`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
