"""Closed planning vocabulary. Experimental reference strategies stay inactive."""
VERSION='subject-focus-v1-skeleton'
VALUES=('person','screen_object','environment','mixed')
def validate_focus(value):
    if value not in VALUES:raise ValueError('subject_focus must be person, screen_object, environment or mixed')
    return value
def strategy(value):
    validate_focus(value)
    return {'subject_focus':value,'policy_version':VERSION,'status':'needs_media_verification','active':False,
        'reference_assets':None,'retention_markers':None}
