from nightshift.lessons import ERROR_TAXONOMY, LessonsLibrary
from nightshift.store import Store


def test_all_error_types_are_valid_lesson_tags(tmp_path):
    with Store(tmp_path / 'lessons.db') as store:
        store.migrate()
        library = LessonsLibrary(store)
        for error_type in ERROR_TAXONOMY:
            library.add(id=error_type, kind='lesson', text='Recorded lesson',
                        tags={'error_type': [error_type]}, replay={'case': error_type})
        assert {lesson['tags']['error_type'][0] for lesson in library.list_lessons()} == set(ERROR_TAXONOMY)
