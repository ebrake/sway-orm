"""Relation targets resolve to one registered model, even when names repeat."""

import pytest

from sway import Field, Model
from sway.exceptions import FieldLookupError
from sway.models.lookups import _resolve_field_path
from sway.models.registry import register_table, unregister_table
from sway.queries.base import _resolve_registered_model
from sway.tests.helpers import StubExecuteClient
from sway.tests.unit import _relation_targets_blog as blog


class Comment(Model):
    """Shares its name with blog.Comment and also links Article."""

    id: int = Field(db_pk=True)
    article: blog.Article

    class Meta:
        is_table = True
        table_name = "forum_comments"


def test_reverse_fk_relation_stores_qualified_target():
    relation = blog.Article._db_meta.relations["comments"]
    assert relation.target == f"{blog.__name__}.Comment"
    assert relation.target_model is blog.Comment


@pytest.mark.asyncio
async def test_reverse_fk_prefetch_ignores_same_named_model_registered_first():
    for model in (blog.Article, Comment, blog.Comment):
        register_table(model)
    client = StubExecuteClient([(["id"], [[1]]), (["id", "article_id"], [])])
    await blog.Article.prefetch("comments").fetch_models(client)
    tables = [call["table"] for call in client.calls]
    assert tables == ["target_articles", "article_comments"]


@pytest.mark.asyncio
async def test_reverse_fk_prefetch_rejects_same_named_parent_in_another_module():
    register_table(blog.Article)
    register_table(Comment)

    class Article(Model):
        id: int = Field(db_pk=True)
        comments: list[Comment] = Field(db_reverse_fk="article")

        class Meta:
            is_table = True
            table_name = "forum_articles"

    client = StubExecuteClient([(["id"], [[1]])])
    with pytest.raises(FieldLookupError) as exc:
        await Article.prefetch("comments").fetch_models(client)
    message = str(exc.value)
    assert "'comments'" in message and "'article'" in message
    assert f"{blog.__name__}.Article" in message
    assert f"{__name__}.{Article.__qualname__}" in message


@pytest.mark.asyncio
async def test_unregistered_qualified_target_does_not_match_a_suffix(monkeypatch):
    monkeypatch.setattr(Comment, "__module__", f"plugins.{blog.__name__}")
    register_table(blog.Article)
    register_table(Comment)
    target = blog.Article._db_meta.relations["comments"].target
    assert _resolve_registered_model(target) is Comment  # String references allow suffixes.
    client = StubExecuteClient([(["id"], [[1]])])
    with pytest.raises(FieldLookupError, match="not registered"):
        await blog.Article.prefetch("comments").fetch_models(client)


def test_join_and_lookup_require_the_annotated_class_key(monkeypatch):
    monkeypatch.setattr(Comment, "__module__", f"plugins.{blog.__name__}")
    for model in (blog.Article, Comment, blog.Comment):
        register_table(model)

    class Reply(Model):
        id: int = Field(db_pk=True)
        comment: blog.Comment

        class Meta:
            is_table = True

    fk = Reply._db_meta.field_metadata["comment"].foreign_key
    assert fk is not None and fk.target_model is blog.Comment
    assert "article_comments" in Reply.join("comment").sql()[0]
    assert _resolve_field_path(Reply, ["comment", "id"]).final_model is blog.Comment

    unregister_table(blog.Comment)
    with pytest.raises(FieldLookupError, match="not registered"):
        Reply.join("comment").sql()
    with pytest.raises(FieldLookupError, match="not registered"):
        _resolve_field_path(Reply, ["comment", "id"])


def test_bare_name_matching_several_models_raises():
    for model in (Comment, blog.Comment):
        register_table(model)
    with pytest.raises(FieldLookupError, match="matches 2 registered models"):
        _resolve_registered_model("Comment")


def test_bare_or_partial_name_resolves_a_unique_model():
    for model in (blog.Article, Comment, blog.Comment):
        register_table(model)
    assert _resolve_registered_model("Article") is blog.Article
    assert _resolve_registered_model("_relation_targets_blog.Comment") is blog.Comment
