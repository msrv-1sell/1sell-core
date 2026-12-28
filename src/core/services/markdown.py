"""
Сервис для рендера Markdown в HTML с санитизацией
"""
import markdown
import bleach
from typing import Optional


class MarkdownRenderer:
    """Сервис для рендера Markdown в HTML с санитизацией"""
    
    # Разрешенные HTML теги
    ALLOWED_TAGS = [
        'p', 'br', 'strong', 'em', 'u', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
        'ul', 'ol', 'li', 'blockquote', 'code', 'pre', 'a', 'img',
        'table', 'thead', 'tbody', 'tr', 'th', 'td', 'div', 'span'
    ]
    
    # Разрешенные атрибуты
    ALLOWED_ATTRIBUTES = {
        'a': ['href', 'title', 'target'],
        'img': ['src', 'alt', 'title', 'width', 'height'],
        'table': ['class'],
        'th': ['class'],
        'td': ['class'],
        'div': ['class'],
        'span': ['class'],
        'code': ['class'],
        'pre': ['class']
    }
    
    # Разрешенные схемы URL
    ALLOWED_PROTOCOLS = ['http', 'https', 'mailto']
    
    @staticmethod
    def _new_parser() -> markdown.Markdown:
        # Reference definitions and extension state belong to one document.
        return markdown.Markdown(
            extensions=[
                'markdown.extensions.tables',
                'markdown.extensions.fenced_code',
                'markdown.extensions.codehilite',
                'markdown.extensions.toc',
                'markdown.extensions.nl2br'
            ],
            extension_configs={
                'markdown.extensions.codehilite': {
                    'css_class': 'highlight'
                }
            }
        )
    
    def render(self, markdown_text: Optional[str]) -> Optional[str]:
        """
        Рендерит Markdown в HTML с санитизацией
        
        Args:
            markdown_text: Текст в формате Markdown
            
        Returns:
            HTML с санитизацией или None если входной текст пустой
        """
        if not markdown_text or not markdown_text.strip():
            return None
        
        html = self._new_parser().convert(markdown_text)
        
        # Санитизируем HTML
        sanitized_html = bleach.clean(
            html,
            tags=self.ALLOWED_TAGS,
            attributes=self.ALLOWED_ATTRIBUTES,
            protocols=self.ALLOWED_PROTOCOLS,
            strip=True
        )
        
        return sanitized_html
    
    def render_product_description(self, description_md: Optional[str]) -> Optional[str]:
        """
        Рендерит описание продукта
        
        Args:
            description_md: Описание продукта в Markdown
            
        Returns:
            HTML описание продукта
        """
        return self.render(description_md)
    
    def render_offer_description(self, description_md: Optional[str]) -> Optional[str]:
        """
        Рендерит описание оффера
        
        Args:
            description_md: Описание оффера в Markdown
            
        Returns:
            HTML описание оффера
        """
        return self.render(description_md)


class SellerMarkdownRenderer(MarkdownRenderer):
    """Keep external images and imported CSS classes out of the seller cabinet."""

    ALLOWED_TAGS = [tag for tag in MarkdownRenderer.ALLOWED_TAGS if tag != 'img']
    ALLOWED_ATTRIBUTES = {'a': ['href', 'title']}


markdown_renderer = MarkdownRenderer()
seller_markdown_renderer = SellerMarkdownRenderer()
