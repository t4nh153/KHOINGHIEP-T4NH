"""
Module lõi giao tiếp trực tiếp với Supabase REST API & Gemini Embedding API.
Thiết kế siêu nhẹ bằng httpx (tốn < 30MB RAM, không xung đột thư viện khi chạy trên Render).
"""

from __future__ import annotations

import math
import os
from typing import Any

import httpx
from dotenv import load_dotenv

load_dotenv()

EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIM = 768


def _l2_normalize(vec: list[float]) -> list[float]:
    """Chuẩn hóa độ dài vector về 1 (bắt buộc khi rút gọn gemini-embedding-001 xuống 768 chiều)."""
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        return vec
    return [round(v / norm, 7) for v in vec]


class SupabaseTutorService:
    """Quản lý cơ sở tri thức Toán - Lý - Hóa và lộ trình học tập trên Supabase."""

    def __init__(
        self,
        supabase_url: str | None = None,
        supabase_key: str | None = None,
        gemini_api_key: str | None = None,
    ) -> None:
        self.supabase_url = (supabase_url or os.getenv("SUPABASE_URL", "")).rstrip("/")
        self.supabase_key = supabase_key or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
        self.gemini_api_key = gemini_api_key or os.getenv("GEMINI_API_KEY", "")

        if not self.supabase_url or not self.supabase_key:
            raise ValueError(
                "Thiếu SUPABASE_URL hoặc SUPABASE_SERVICE_ROLE_KEY trong file .env!"
            )
        if not self.gemini_api_key:
            raise ValueError("Thiếu GEMINI_API_KEY trong file .env!")

        self._rest_url = f"{self.supabase_url}/rest/v1"
        self._headers = {
            "apikey": self.supabase_key,
            "Authorization": f"Bearer {self.supabase_key}",
            "Content-Type": "application/json",
        }
        self._http = httpx.Client(timeout=30.0)

    def close(self) -> None:
        self._http.close()

    # ------------------------------------------------------------------
    # 1. TẠO VECTOR EMBEDDING (GEMINI REST API - KHÔNG TỐN RAM SERVER)
    # ------------------------------------------------------------------
    def embed_text(
        self,
        text: str,
        task_type: str = "RETRIEVAL_QUERY",
        title: str | None = None,
    ) -> list[float]:
        """
        Biến câu hỏi hoặc đoạn giáo án thành vector 768 chiều.
        task_type: 'RETRIEVAL_DOCUMENT' khi nạp PDF, 'RETRIEVAL_QUERY' khi học sinh hỏi.
        """
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{EMBEDDING_MODEL}:embedContent?key={self.gemini_api_key}"
        )
        payload: dict[str, Any] = {
            "model": f"models/{EMBEDDING_MODEL}",
            "content": {"parts": [{"text": text[:8000]}]},
            "taskType": task_type,
            "outputDimensionality": EMBEDDING_DIM,
        }
        if title and task_type == "RETRIEVAL_DOCUMENT":
            payload["title"] = title[:200]

        resp = self._http.post(url, json=payload)
        resp.raise_for_status()
        values = resp.json()["embedding"]["values"]
        return _l2_normalize(values)

    # ------------------------------------------------------------------
    # 2. QUẢN LÝ KHO TRI THỨC GIÁO ÁN & BÀI TẬP (RAG)
    # ------------------------------------------------------------------
    def insert_knowledge_batch(self, items: list[dict[str, Any]]) -> int:
        """Lưu danh sách các mục kiến thức (đã có embedding) lên bảng knowledge_base."""
        if not items:
            return 0
        headers = {**self._headers, "Prefer": "return=minimal"}
        resp = self._http.post(
            f"{self._rest_url}/knowledge_base",
            headers=headers,
            json=items,
        )
        resp.raise_for_status()
        return len(items)

    def search_knowledge(
        self,
        query: str,
        subject: str | None = None,
        grade: int | None = None,
        doc_type: str | None = None,
        difficulty: str | None = None,
        keyword: str | None = None,
        limit: int = 4,
    ) -> list[dict[str, Any]]:
        """Tìm kiếm giáo án/bài tập liên quan nhất từ kho tri thức Supabase."""
        query_vec = self.embed_text(query, task_type="RETRIEVAL_QUERY")
        payload = {
            "query_embedding": query_vec,
            "filter_subject": subject,
            "filter_grade": grade,
            "filter_doc_type": doc_type,
            "filter_difficulty": difficulty,
            "keyword_query": keyword,
            "match_threshold": 0.30,
            "match_count": limit,
        }
        resp = self._http.post(
            f"{self._rest_url}/rpc/match_knowledge",
            headers=self._headers,
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()

    # ------------------------------------------------------------------
    # 3. QUẢN LÝ HỒ SƠ HỌC SINH & LỘ TRÌNH HỌC TẬP GIA SƯ
    # ------------------------------------------------------------------
    def get_curriculum_topics(
        self, subject: str, grade: int
    ) -> list[dict[str, Any]]:
        """Lấy danh sách chuyên đề theo thứ tự lộ trình chuẩn của môn và khối lớp."""
        resp = self._http.get(
            f"{self._rest_url}/curriculum_tree",
            headers=self._headers,
            params={
                "subject": f"eq.{subject}",
                "grade": f"eq.{grade}",
                "order": "order_index.asc",
            },
        )
        resp.raise_for_status()
        return resp.json()

    def get_tutor_context(self, student_id: str = "default_student") -> dict[str, Any]:
        """
        Lấy toàn bộ hồ sơ học sinh, bài đang học hiện tại, bài tiếp theo trên lộ trình
        và các lỗi sai gần nhất để Gia sư chủ động dẫn dắt buổi học.
        """
        # 1. Lấy hồ sơ học sinh (nếu chưa có thì tự khởi tạo)
        resp = self._http.get(
            f"{self._rest_url}/student_profiles",
            headers=self._headers,
            params={"student_id": f"eq.{student_id}"},
        )
        resp.raise_for_status()
        profiles = resp.json()

        if not profiles:
            profile = self.setup_student_roadmap(
                student_id=student_id,
                student_name="Bạn học sinh",
                grade=12,
                active_subject="toan",
                target_goal="Nắm vững kiến thức Toán - Lý - Hóa THPT",
            )
        else:
            profile = profiles[0]

        subject = profile["active_subject"]
        grade = profile["current_grade"]
        topics = self.get_curriculum_topics(subject, grade)

        current_topic = None
        next_topic = None
        current_code = profile.get("current_topic_code")

        for idx, t in enumerate(topics):
            if t["topic_code"] == current_code:
                current_topic = t
                if idx + 1 < len(topics):
                    next_topic = topics[idx + 1]
                break

        if current_topic is None and topics:
            current_topic = topics[0]
            next_topic = topics[1] if len(topics) > 1 else None

        # 2. Lấy 3 nhật ký buổi học gần nhất
        log_resp = self._http.get(
            f"{self._rest_url}/study_logs",
            headers=self._headers,
            params={
                "student_id": f"eq.{student_id}",
                "order": "created_at.desc",
                "limit": "3",
            },
        )
        log_resp.raise_for_status()
        recent_logs = log_resp.json()

        mastered_count = len(profile.get("mastered_topics") or [])
        total_topics = len(topics) if topics else 1
        progress_percent = min(100, round((mastered_count / total_topics) * 100))

        return {
            "profile": profile,
            "current_topic": current_topic,
            "next_topic": next_topic,
            "progress_percent": progress_percent,
            "recent_logs": recent_logs,
        }

    def setup_student_roadmap(
        self,
        student_id: str = "default_student",
        student_name: str = "Bạn học sinh",
        grade: int = 12,
        active_subject: str = "toan",
        target_goal: str = "Ôn thi THPT",
        start_topic_code: str | None = None,
    ) -> dict[str, Any]:
        """Khởi tạo hoặc đổi lộ trình học tập cho học sinh."""
        if not start_topic_code:
            topics = self.get_curriculum_topics(active_subject, grade)
            start_topic_code = topics[0]["topic_code"] if topics else None

        payload = {
            "student_id": student_id,
            "student_name": student_name,
            "current_grade": grade,
            "active_subject": active_subject,
            "target_goal": target_goal,
            "current_topic_code": start_topic_code,
        }
        headers = {
            **self._headers,
            "Prefer": "resolution=merge-duplicates,return=representation",
        }
        resp = self._http.post(
            f"{self._rest_url}/student_profiles",
            headers=headers,
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()[0]

    def record_study_session(
        self,
        student_id: str,
        subject: str,
        topic_code: str,
        understanding_score: int,
        mistakes_note: str = "",
        tutor_summary: str = "",
    ) -> dict[str, Any]:
        """
        Ghi nhận kết quả buổi học.
        - Nếu điểm hiểu bài >= 8/10: Tự động đánh dấu hoàn thành chuyên đề và mở khóa bài tiếp theo!
        - Nếu có lỗi sai: Lưu vào danh sách điểm yếu cần ôn lại.
        """
        # 1. Ghi vào bảng study_logs
        log_headers = {**self._headers, "Prefer": "return=minimal"}
        self._http.post(
            f"{self._rest_url}/study_logs",
            headers=log_headers,
            json={
                "student_id": student_id,
                "subject": subject,
                "topic_code": topic_code,
                "understanding_score": understanding_score,
                "mistakes_note": mistakes_note,
                "tutor_summary": tutor_summary,
            },
        ).raise_for_status()

        # 2. Cập nhật tiến độ trong student_profiles
        ctx = self.get_tutor_context(student_id)
        profile = ctx["profile"]
        mastered: list[str] = list(profile.get("mastered_topics") or [])
        weak_points: list[dict[str, str]] = list(profile.get("weak_points") or [])
        new_current_code = profile.get("current_topic_code")
        advanced_to_next = False

        if mistakes_note.strip():
            weak_points.append({"topic": topic_code, "note": mistakes_note.strip()})
            weak_points = weak_points[-8:]  # Giữ tối đa 8 lỗi gần nhất để nhắc ôn tập

        if understanding_score >= 8:
            if topic_code and topic_code not in mastered:
                mastered.append(topic_code)
            if ctx["next_topic"] and topic_code == new_current_code:
                new_current_code = ctx["next_topic"]["topic_code"]
                advanced_to_next = True

        update_headers = {**self._headers, "Prefer": "return=representation"}
        upd_resp = self._http.patch(
            f"{self._rest_url}/student_profiles",
            headers=update_headers,
            params={"student_id": f"eq.{student_id}"},
            json={
                "mastered_topics": mastered,
                "weak_points": weak_points,
                "current_topic_code": new_current_code,
                "total_sessions": int(profile.get("total_sessions") or 0) + 1,
            },
        )
        upd_resp.raise_for_status()

        return {
            "advanced_to_next": advanced_to_next,
            "new_current_topic_code": new_current_code,
            "mastered_count": len(mastered),
        }
