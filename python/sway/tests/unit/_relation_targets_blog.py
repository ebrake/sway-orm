"""Blog models for test_relation_targets, kept in their own module."""

from sway import Field, Model


class Article(Model):
    id: int = Field(db_pk=True)
    comments: list[Comment] = Field(db_reverse_fk="article")

    class Meta:
        is_table = True
        table_name = "target_articles"


class Comment(Model):
    id: int = Field(db_pk=True)
    article: Article

    class Meta:
        is_table = True
        table_name = "article_comments"
