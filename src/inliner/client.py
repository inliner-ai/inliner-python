import httpx
import re
import time
import base64
from typing import List, Optional, Dict, Any, Union, BinaryIO

class InlinerError(Exception):
    """Base exception for Inliner API errors."""
    pass

class InlinerClient:
    """Official Python client for Inliner.ai"""

    def __init__(
        self, 
        api_key: str, 
        api_url: str = "https://api.inliner.ai", 
        image_url: str = "https://img.inliner.ai"
    ):
        self.api_key = api_key
        self.api_url = api_url.rstrip("/")
        self.image_url = image_url.rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

    def _api_fetch(self, method: str, path: str, **kwargs) -> Any:
        url = f"{self.api_url}/{path.lstrip('/')}"
        
        # Extract json or files from kwargs to handle them correctly
        json_data = kwargs.pop("json", None)
        params = kwargs.pop("params", None)
        files = kwargs.pop("files", None)
        data = kwargs.pop("data", None)

        headers = self.headers.copy()
        if files:
            # httpx handles boundary for multipart/form-data
            headers.pop("Content-Type", None)

        with httpx.Client() as client:
            response = client.request(
                method, 
                url, 
                headers=headers, 
                json=json_data, 
                params=params,
                files=files,
                data=data,
                timeout=60.0,
                **kwargs
            )
            
            if response.status_code >= 400:
                try:
                    error_msg = response.json().get("message", response.text)
                except:
                    error_msg = response.text
                raise InlinerError(f"Inliner API error {response.status_code}: {error_msg}")
            
            return response.json()

    # --- Generation & Editing ---

    def generate_image(
        self, 
        project: str, 
        prompt: str, 
        width: Optional[int] = None, 
        height: Optional[int] = None, 
        format: str = "png",
        smart_url: bool = True
    ) -> Dict[str, Any]:
        """Generate a new image from a prompt."""
        
        recommended_slug = None
        if smart_url:
            try:
                rec = self._api_fetch("POST", "url/recommend", json={
                    "prompt": prompt,
                    "project": project,
                    "width": width,
                    "height": height,
                    "extension": format
                })
                recommended_slug = rec.get("recommended_slug")
            except:
                recommended_slug = self.slugify(prompt)

        slug = recommended_slug or self.slugify(prompt)
        
        result = self._api_fetch("POST", "content/generate", json={
            "prompt": prompt,
            "project": project,
            "slug": slug,
            "width": width,
            "height": height,
            "extension": format
        })

        content_path = result.get("prompt", "").lstrip("/") or f"{project}/{slug}.{format}"
        
        # Check if returned inline
        if result.get("mediaAsset", {}).get("data"):
            return self._wrap_result(result["mediaAsset"]["data"], content_path)

        return self.poll_image(content_path, "Generating")

    def edit_image(
        self,
        source: Union[str, bytes, BinaryIO],
        instruction: str,
        project: Optional[str] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        format: str = "png"
    ) -> Dict[str, Any]:
        """Edit an existing image or a local file."""
        edit_slug = self.slugify(instruction)
        dims = f"_{width}x{height}" if width and height else ""

        if isinstance(source, str) and source.startswith(("http://", "https://")):
            # URL chaining
            path = source.split("img.inliner.ai/")[-1].split("?")[0]
            content_path = f"{path.lstrip('/')}/{edit_slug}{dims}.{format}"
            return self.poll_image(content_path, "Editing")
        else:
            # Upload then edit
            if not project:
                raise InlinerError("project is required when editing local files")
            
            upload_name = self.slugify(f"edit-source-{int(time.time())}")
            upload = self.upload_image(source, f"{upload_name}.png", project=project, slug=upload_name)
            
            uploaded_path = upload["content"]["prompt"].lstrip("/")
            content_path = f"{uploaded_path}/{edit_slug}{dims}.{format}"
            return self.poll_image(content_path, "Editing")

    def poll_image(self, content_path: str, label: str, max_seconds: int = 180) -> Dict[str, Any]:
        """Poll the request-json endpoint until the image is ready."""
        json_path = f"content/request-json/{content_path}"
        img_url = f"{self.image_url}/{content_path}"
        
        attempts = 0
        max_attempts = max_seconds // 3

        while attempts < max_attempts:
            url = f"{self.api_url}/{json_path}"
            with httpx.Client() as client:
                res = client.get(url, headers={"Authorization": f"Bearer {self.api_key}"})
                
                if res.status_code == 200:
                    data = res.json()
                    if data.get("mediaAsset", {}).get("data"):
                        return self._wrap_result(data["mediaAsset"]["data"], content_path)
                    
                    # Fallback to CDN fetch
                    cdn_res = client.get(img_url)
                    if cdn_res.status_code == 200:
                        return {
                            "data": cdn_res.content,
                            "url": img_url,
                            "content_path": content_path
                        }
                
                if res.status_code not in (200, 202):
                    raise InlinerError(f"{label} failed ({res.status_code}): {res.text}")
            
            time.sleep(3)
            attempts += 1
            
        raise InlinerError(f"{label} timed out after {max_seconds}s")

    # --- Asset Management ---

    def upload_image(
        self,
        file: Union[bytes, BinaryIO],
        filename: str,
        project: str,
        slug: Optional[str] = None,
        title: Optional[str] = None,
        description: Optional[str] = None,
        tags: Optional[List[str]] = None,
        collection_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Upload an image file with optional metadata overrides."""
        
        files = {"file": (filename, source_to_bytes(file))}
        data = {
            "project": project,
            "prompt": slug or self.slugify(filename.split(".")[0])
        }
        
        if title: data["title"] = title
        if description: data["description"] = description
        if collection_id: data["collectionId"] = collection_id
        
        # httpx handles list parameters by multiple entries
        # but the backend expects tags[]
        params = []
        if tags:
            for tag in tags:
                params.append(("tags[]", tag))

        return self._api_fetch("POST", "content/upload", data=data, files=files, params=params)

    def list_images(
        self, 
        project_id: Optional[str] = None, 
        page: int = 1, 
        page_size: int = 50, 
        search: Optional[str] = None
    ) -> Dict[str, Any]:
        """List images with pagination and search."""
        params = {"page": page, "pageSize": page_size}
        if project_id: params["projectId"] = project_id
        if search: params["search"] = search
        
        return self._api_fetch("GET", "content/images", params=params)

    def search(
        self, 
        expression: str, 
        sort_by: str = "created_at", 
        direction: str = "desc", 
        max_results: int = 50,
        next_cursor: Optional[str] = None
    ) -> Dict[str, Any]:
        """Search using the Inliner expression engine."""
        params = {
            "expression": expression,
            "sort_by": sort_by,
            "direction": direction,
            "max_results": max_results
        }
        if next_cursor: params["next_cursor"] = next_cursor
        
        return self._api_fetch("GET", "content/search", params=params)

    def delete_images(self, content_ids: List[str]) -> Dict[str, Any]:
        """Delete multiple images by ID."""
        return self._api_fetch("POST", "content/delete", json={"contentIds": content_ids})

    def rename_image(self, content_id: str, new_url: str) -> Dict[str, Any]:
        """Update an image's project or slug."""
        return self._api_fetch("POST", f"content/rename/{content_id}", json={"newUrl": new_url})

    # --- Tagging ---

    def get_all_tags(self) -> List[Dict[str, Any]]:
        """Get all tags for the account with usage counts."""
        return self._api_fetch("GET", "content/tags")

    def add_tags(self, content_ids: List[str], tags: List[str]) -> Dict[str, Any]:
        """Add tags to content items."""
        return self._api_fetch("POST", "content/tags", json={"contentIds": content_ids, "tags": tags})

    def remove_tags(self, content_ids: List[str], tags: List[str]) -> Dict[str, Any]:
        """Remove specific tags from content items."""
        return self._api_fetch("POST", "content/tags/remove", json={"contentIds": content_ids, "tags": tags})

    def replace_tags(self, content_ids: List[str], tags: List[str]) -> Dict[str, Any]:
        """Replace all tags on content items."""
        return self._api_fetch("POST", "content/tags/replace", json={"contentIds": content_ids, "tags": tags})

    # --- Projects ---

    def list_projects(self) -> Dict[str, Any]:
        """List all projects for the account."""
        return self._api_fetch("GET", "account/projects")

    def create_project(
        self, 
        project: str, 
        display_name: str, 
        description: Optional[str] = None, 
        is_default: bool = False
    ) -> Dict[str, Any]:
        """Create a new project namespace."""
        payload = {"project": project, "displayName": display_name, "isDefault": is_default}
        if description: payload["description"] = description
        return self._api_fetch("POST", "account/projects", json=payload)

    def get_project_details(self, project_id: str) -> Dict[str, Any]:
        """Get detailed configuration for a specific project."""
        return self._api_fetch("GET", f"account/projects/{project_id}")

    # --- Helpers ---

    def build_image_url(self, project: str, description: str, width: int, height: int, format: str = "png") -> str:
        """Build a properly formatted Inliner CDN URL."""
        slug = self.slugify(description)
        return f"{self.image_url}/{project}/{slug}_{width}x{height}.{format}"

    def slugify(self, text: str) -> str:
        """Create a URL-friendly slug."""
        text = text.lower()
        text = re.sub(r"[^a-z0-9-]+", "-", text)
        text = re.sub(r"-+", "-", text)
        return text.strip("-")

    def _wrap_result(self, b64_data: str, content_path: str) -> Dict[str, Any]:
        """Convert base64 response to binary result."""
        if "," in b64_data:
            b64_data = b64_data.split(",")[1]
        
        return {
            "data": base64.b64decode(b64_data),
            "url": f"{self.image_url}/{content_path}",
            "content_path": content_path
        }

def source_to_bytes(source: Union[bytes, BinaryIO]) -> bytes:
    """Helper to ensure source is bytes."""
    if hasattr(source, "read"):
        return source.read()
    return source
