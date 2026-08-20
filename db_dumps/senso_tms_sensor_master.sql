-- MySQL dump 10.13  Distrib 8.0.44, for Win64 (x86_64)
--
-- Host: localhost    Database: senso_tms
-- ------------------------------------------------------
-- Server version	8.0.44

/*!40101 SET @OLD_CHARACTER_SET_CLIENT=@@CHARACTER_SET_CLIENT */;
/*!40101 SET @OLD_CHARACTER_SET_RESULTS=@@CHARACTER_SET_RESULTS */;
/*!40101 SET @OLD_COLLATION_CONNECTION=@@COLLATION_CONNECTION */;
/*!50503 SET NAMES utf8 */;
/*!40103 SET @OLD_TIME_ZONE=@@TIME_ZONE */;
/*!40103 SET TIME_ZONE='+00:00' */;
/*!40014 SET @OLD_UNIQUE_CHECKS=@@UNIQUE_CHECKS, UNIQUE_CHECKS=0 */;
/*!40014 SET @OLD_FOREIGN_KEY_CHECKS=@@FOREIGN_KEY_CHECKS, FOREIGN_KEY_CHECKS=0 */;
/*!40101 SET @OLD_SQL_MODE=@@SQL_MODE, SQL_MODE='NO_AUTO_VALUE_ON_ZERO' */;
/*!40111 SET @OLD_SQL_NOTES=@@SQL_NOTES, SQL_NOTES=0 */;

--
-- Table structure for table `sensor_master`
--

DROP TABLE IF EXISTS `sensor_master`;
/*!40101 SET @saved_cs_client     = @@character_set_client */;
/*!50503 SET character_set_client = utf8mb4 */;
CREATE TABLE `sensor_master` (
  `id` bigint NOT NULL AUTO_INCREMENT,
  `active` bit(1) NOT NULL,
  `ch4_critical_ppm` int DEFAULT NULL,
  `ch4_warning_ppm` int DEFAULT NULL,
  `city` varchar(255) DEFAULT NULL,
  `co2_critical_ppm` int DEFAULT NULL,
  `co2_warning_ppm` int DEFAULT NULL,
  `device_id` varchar(255) NOT NULL,
  `h2s_critical_ppm` int DEFAULT NULL,
  `h2s_warning_ppm` int DEFAULT NULL,
  `lat` double DEFAULT NULL,
  `lng` double DEFAULT NULL,
  `location` varchar(255) DEFAULT NULL,
  `name` varchar(255) DEFAULT NULL,
  `nh3_critical_ppm` int DEFAULT NULL,
  `nh3_warning_ppm` int DEFAULT NULL,
  `risk_critical_pct` int DEFAULT NULL,
  `risk_warning_pct` int DEFAULT NULL,
  `tank_height_cm` int DEFAULT NULL,
  `ward` varchar(255) DEFAULT NULL,
  `water_critical_pct` int DEFAULT NULL,
  `water_low_pct` int DEFAULT NULL,
  `zone` varchar(255) DEFAULT NULL,
  `area_id` bigint DEFAULT NULL,
  `installed_at` datetime(6) DEFAULT NULL,
  `uninstalled_at` datetime(6) DEFAULT NULL,
  `toilet_id` bigint DEFAULT NULL,
  `offline_threshold_minutes` int DEFAULT NULL,
  PRIMARY KEY (`id`),
  KEY `FK9egv5vqd7ejx6xijargoufslh` (`area_id`),
  KEY `idx_sensor_device_id` (`device_id`),
  KEY `idx_sensor_device_active` (`device_id`,`uninstalled_at`),
  KEY `idx_sensor_toilet_active` (`toilet_id`,`uninstalled_at`),
  CONSTRAINT `FK9egv5vqd7ejx6xijargoufslh` FOREIGN KEY (`area_id`) REFERENCES `areas` (`id`),
  CONSTRAINT `FKk5h8r3w9jc9yc87xlyf1r5hx` FOREIGN KEY (`toilet_id`) REFERENCES `toilets` (`id`)
) ENGINE=InnoDB AUTO_INCREMENT=23 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
/*!40101 SET character_set_client = @saved_cs_client */;
/*!40103 SET TIME_ZONE=@OLD_TIME_ZONE */;

/*!40101 SET SQL_MODE=@OLD_SQL_MODE */;
/*!40014 SET FOREIGN_KEY_CHECKS=@OLD_FOREIGN_KEY_CHECKS */;
/*!40014 SET UNIQUE_CHECKS=@OLD_UNIQUE_CHECKS */;
/*!40101 SET CHARACTER_SET_CLIENT=@OLD_CHARACTER_SET_CLIENT */;
/*!40101 SET CHARACTER_SET_RESULTS=@OLD_CHARACTER_SET_RESULTS */;
/*!40101 SET COLLATION_CONNECTION=@OLD_COLLATION_CONNECTION */;
/*!40111 SET SQL_NOTES=@OLD_SQL_NOTES */;

-- Dump completed on 2026-07-04 15:16:40
